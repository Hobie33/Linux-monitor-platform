// SPDX-License-Identifier: GPL-2.0-only
#include <linux/fs.h>
#include <linux/ktime.h>
#include <linux/miscdevice.h>
#include <linux/module.h>
#include <linux/pid.h>
#include <linux/sched/task.h>
#include <linux/seq_file.h>
#include <linux/slab.h>
#include <linux/spinlock.h>
#include <linux/tracepoint.h>
#include <trace/events/sched.h>

static int tid;
module_param(tid, int, 0444);
MODULE_PARM_DESC(tid, "Existing Linux thread ID to observe");

static struct pid *target;
static struct tracepoint *wakeup_tp, *switch_tp;
static DEFINE_RAW_SPINLOCK(stats_lock);
#define EVENT_CAPACITY 256

struct sched_event {
	u64 seq;
	u64 updated_ns;
	u64 wait_ns;
};

static struct sched_event events[EVENT_CAPACITY];
static u64 generation_ns;
static u64 pending_ns;
static struct {
	u64 samples;
	u64 last_ns;
	u64 max_ns;
	u64 updated_ns;
} stats;

static void on_wakeup(void *context, struct task_struct *task)
{
	unsigned long flags;

	if (task_pid(task) != target)
		return;

	raw_spin_lock_irqsave(&stats_lock, flags);
	if (!pending_ns)
		pending_ns = ktime_get_ns();
	raw_spin_unlock_irqrestore(&stats_lock, flags);
}

static void on_switch(void *context, bool preempt, struct task_struct *prev,
		      struct task_struct *next, unsigned int prev_state)
{
	unsigned long flags;
	u64 now;

	if (task_pid(next) != target)
		return;

	raw_spin_lock_irqsave(&stats_lock, flags);
	if (pending_ns) {
		now = ktime_get_ns();
		stats.last_ns = now - pending_ns;
		stats.max_ns = max(stats.max_ns, stats.last_ns);
		stats.updated_ns = now;
		events[stats.samples % EVENT_CAPACITY] = (struct sched_event){
			.seq = stats.samples + 1,
			.updated_ns = now,
			.wait_ns = stats.last_ns,
		};
		stats.samples++;
		pending_ns = 0;
	}
	raw_spin_unlock_irqrestore(&stats_lock, flags);
}

static void find_tracepoint(struct tracepoint *tp, void *context)
{
	if (!strcmp(tp->name, "sched_wakeup"))
		wakeup_tp = tp;
	else if (!strcmp(tp->name, "sched_switch"))
		switch_tp = tp;
}

static int show_stats(struct seq_file *seq, void *unused)
{
	unsigned long flags;
	typeof(stats) snapshot;

	raw_spin_lock_irqsave(&stats_lock, flags);
	snapshot = stats;
	raw_spin_unlock_irqrestore(&stats_lock, flags);

	seq_printf(seq, "tid %d\nsamples %llu\nlast_ns %llu\nmax_ns %llu\nupdated_ns %llu\n",
		   tid, snapshot.samples, snapshot.last_ns, snapshot.max_ns,
		   snapshot.updated_ns);
	return 0;
}

static int open_stats(struct inode *inode, struct file *file)
{
	return single_open(file, show_stats, NULL);
}

static const struct file_operations sched_stats_ops = {
	.owner = THIS_MODULE,
	.open = open_stats,
	.read = seq_read,
	.llseek = seq_lseek,
	.release = single_release,
};

static struct miscdevice sched_stats_dev = {
	.minor = MISC_DYNAMIC_MINOR,
	.name = "linux_monitor_sched",
	.fops = &sched_stats_ops,
	.mode = 0440,
};

static int show_events(struct seq_file *seq, void *unused)
{
	struct sched_event *snapshot;
	unsigned long flags;
	u64 total, first;
	unsigned int count, i;

	snapshot = kmalloc_array(EVENT_CAPACITY, sizeof(*snapshot), GFP_KERNEL);
	if (!snapshot)
		return -ENOMEM;

	raw_spin_lock_irqsave(&stats_lock, flags);
	total = stats.samples;
	count = min_t(u64, total, EVENT_CAPACITY);
	first = total - count;
	for (i = 0; i < count; i++)
		snapshot[i] = events[(first + i) % EVENT_CAPACITY];
	raw_spin_unlock_irqrestore(&stats_lock, flags);

	seq_printf(seq, "v1 %d %llu %llu %u\n", tid, generation_ns, first, count);
	for (i = 0; i < count; i++)
		seq_printf(seq, "%llu %llu %llu\n", snapshot[i].seq,
			   snapshot[i].updated_ns, snapshot[i].wait_ns);

	kfree(snapshot);
	return 0;
}

static int open_events(struct inode *inode, struct file *file)
{
	/* Each row is bounded by three u64 values, separators and a newline. */
	return single_open_size(file, show_events, NULL, EVENT_CAPACITY * 64 + 96);
}

static const struct file_operations sched_events_ops = {
	.owner = THIS_MODULE,
	.open = open_events,
	.read = seq_read,
	.llseek = seq_lseek,
	.release = single_release,
};

static struct miscdevice sched_events_dev = {
	.minor = MISC_DYNAMIC_MINOR,
	.name = "linux_monitor_sched_events",
	.fops = &sched_events_ops,
	.mode = 0440,
};

static int __init linux_monitor_init(void)
{
	struct task_struct *task;
	int ret;

	if (tid <= 0)
		return -EINVAL;
	generation_ns = ktime_get_ns();
	target = find_get_pid(tid);
	task = get_pid_task(target, PIDTYPE_PID);
	if (!task) {
		ret = -ESRCH;
		goto release_pid;
	}
	put_task_struct(task);

	check_trace_callback_type_sched_wakeup(on_wakeup);
	check_trace_callback_type_sched_switch(on_switch);
	for_each_kernel_tracepoint(find_tracepoint, NULL);
	if (!wakeup_tp || !switch_tp) {
		ret = -EOPNOTSUPP;
		goto release_pid;
	}
	ret = tracepoint_probe_register(wakeup_tp, on_wakeup, NULL);
	if (ret)
		goto release_pid;
	ret = tracepoint_probe_register(switch_tp, on_switch, NULL);
	if (ret)
		goto remove_wakeup;
	ret = misc_register(&sched_stats_dev);
	if (ret)
		goto remove_switch;
	ret = misc_register(&sched_events_dev);
	if (!ret)
		return 0;

	misc_deregister(&sched_stats_dev);
remove_switch:
	tracepoint_probe_unregister(switch_tp, on_switch, NULL);
remove_wakeup:
	tracepoint_probe_unregister(wakeup_tp, on_wakeup, NULL);
	tracepoint_synchronize_unregister();
release_pid:
	put_pid(target);
	return ret;
}

static void __exit linux_monitor_exit(void)
{
	misc_deregister(&sched_events_dev);
	misc_deregister(&sched_stats_dev);
	tracepoint_probe_unregister(switch_tp, on_switch, NULL);
	tracepoint_probe_unregister(wakeup_tp, on_wakeup, NULL);
	tracepoint_synchronize_unregister();
	put_pid(target);
}

module_init(linux_monitor_init);
module_exit(linux_monitor_exit);
MODULE_LICENSE("GPL");
MODULE_DESCRIPTION("Single-thread wake-to-run observations for Linux Monitor");
