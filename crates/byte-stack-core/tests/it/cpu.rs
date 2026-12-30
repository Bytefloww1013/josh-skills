//! Limits on the CPU time of work that takes linear time.

use std::time::Duration;

use rustix::time::{ClockId, clock_gettime};

/// The CPU time that linear work never needs, even on a slow machine with an unoptimized build.
const CPU_LIMIT: Duration = Duration::from_secs(20);

/// Counts the CPU time of the thread that made it.
///
/// Other programs can make a thread wait for a core. That adds to the time on a wall clock, and not to this one.
pub struct CpuClock(Duration);

impl CpuClock {
    pub fn start() -> Self {
        Self(thread_cpu_time())
    }

    /// Fails when the thread has used more CPU time since the start than linear work does.
    pub fn check(&self, what: &str) {
        let took = thread_cpu_time().saturating_sub(self.0);
        assert!(took < CPU_LIMIT, "{what} took {took:?} of CPU time");
    }
}

fn thread_cpu_time() -> Duration {
    clock_gettime(ClockId::ThreadCPUTime)
        .try_into()
        .expect("a CPU time is never negative")
}

/// Fails when the work takes far more CPU time than linear work does. The work must stay on this thread.
pub fn is_fast<T>(what: &str, work: impl FnOnce() -> T) -> T {
    let clock = CpuClock::start();
    let out = work();
    clock.check(what);
    out
}
