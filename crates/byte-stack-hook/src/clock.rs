//! Times: seconds since 1970, a transcript's time stamps, and the local time for a file name or a message.

use std::ffi::OsString;
use std::path::Path;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use byte_stack_core::proc::{Call, EnvMap, Runner};

const DAY: i64 = 86_400;

/// Returns the seconds since 1970, with a fraction.
pub(crate) fn now() -> f64 {
    seconds(SystemTime::now())
}

pub(crate) fn seconds(time: SystemTime) -> f64 {
    time.duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs_f64()
}

/// Returns when a file last changed.
pub(crate) fn modified(path: &Path) -> Option<f64> {
    path.metadata()
        .and_then(|meta| meta.modified())
        .ok()
        .map(seconds)
}

/// Reads a time stamp such as `2026-11-14T03:21:07.512Z` or one with an offset such as `+02:00`.
///
/// A stamp without a zone counts as UTC.
pub(crate) fn parse_iso(stamp: &str) -> Option<f64> {
    let (date, time) = stamp.split_once(['T', ' '])?;
    let mut date = date.splitn(3, '-').map(|part| part.parse::<i64>().ok());
    let (year, month, day) = (date.next()??, date.next()??, date.next()??);
    let (clock, offset) = match time.find(['Z', '+', '-']) {
        Some(at) => (&time[..at], zone_seconds(&time[at..])?),
        None => (time, 0),
    };
    let mut clock = clock.splitn(3, ':');
    let hour: i64 = clock.next()?.parse().ok()?;
    let minute: i64 = clock.next()?.parse().ok()?;
    let second: f64 = clock.next().unwrap_or("0").parse().ok()?;
    let is_valid = (1970..=9999).contains(&year)
        && (1..=12).contains(&month)
        && (1..=31).contains(&day)
        && (0..24).contains(&hour)
        && (0..60).contains(&minute)
        && (0.0..61.0).contains(&second);
    let whole = days_from_civil(year, month, day) * DAY + hour * 3600 + minute * 60 - offset;
    let whole = Duration::from_secs(u64::try_from(whole).ok()?);
    is_valid.then_some(whole.as_secs_f64() + second)
}

fn zone_seconds(zone: &str) -> Option<i64> {
    if zone == "Z" {
        return Some(0);
    }
    let sign = if zone.starts_with('-') { -1 } else { 1 };
    let (hours, minutes) = zone.get(1..)?.split_once(':')?;
    Some(sign * (hours.parse::<i64>().ok()? * 3600 + minutes.parse::<i64>().ok()? * 60))
}

/// Counts the days from 1970-01-01. The year starts in March here, so a leap day is a year's last day.
fn days_from_civil(year: i64, month: i64, day: i64) -> i64 {
    let year = if month <= 2 { year - 1 } else { year };
    let day_of_year = (153 * ((month + 9) % 12) + 2) / 5 + day - 1;
    let day_of_era = (year % 400) * 365 + (year % 400) / 4 - (year % 400) / 100 + day_of_year;
    year / 400 * 146_097 + day_of_era - 719_468
}

/// The reverse of [`days_from_civil`].
fn civil_from_days(days: i64) -> (i64, i64, i64) {
    let days = days + 719_468;
    let (era, day_of_era) = (days / 146_097, days % 146_097);
    let year = (day_of_era - day_of_era / 1460 + day_of_era / 36_524 - day_of_era / 146_096) / 365;
    let day_of_year = day_of_era - (365 * year + year / 4 - year / 100);
    let month = (5 * day_of_year + 2) / 153;
    let day = day_of_year - (153 * month + 2) / 5 + 1;
    let month = (month + 2) % 12 + 1;
    (era * 400 + year + i64::from(month <= 2), month, day)
}

/// Writes the time as `20261114-001459`, in local time.
///
/// The standard library has no time zones, so `date` writes it. Without a working `date` it is UTC.
pub(crate) fn file_stamp(runner: &Runner, env: &EnvMap) -> String {
    date(runner, env, &["+%Y%m%d-%H%M%S".into()], 15).unwrap_or_else(|| {
        #[expect(
            clippy::cast_possible_truncation,
            reason = "whole seconds fit for ages"
        )]
        let now = now() as i64;
        let (year, month, day) = civil_from_days(now.div_euclid(DAY));
        let clock = clock_text(now, "");
        format!("{year:04}{month:02}{day:02}-{clock}")
    })
}

/// Writes when a file last changed as `00:14:59`, in local time.
pub(crate) fn file_time(runner: &Runner, env: &EnvMap, path: &Path) -> String {
    let args = ["-r".into(), path.as_os_str().to_owned(), "+%H:%M:%S".into()];
    date(runner, env, &args, 8).unwrap_or_else(|| {
        #[expect(
            clippy::cast_possible_truncation,
            reason = "whole seconds fit for ages"
        )]
        let at = modified(path).unwrap_or_default() as i64;
        clock_text(at, ":") + " UTC"
    })
}

fn clock_text(at: i64, between: &str) -> String {
    let second = at.rem_euclid(DAY);
    let (hour, minute, second) = (second / 3600, second / 60 % 60, second % 60);
    format!("{hour:02}{between}{minute:02}{between}{second:02}")
}

fn date(runner: &Runner, env: &EnvMap, args: &[OsString], length: usize) -> Option<String> {
    let call = Call::new(
        "date",
        args.iter().cloned(),
        env.clone(),
        Duration::from_secs(5),
    );
    let output = runner
        .run(&call)
        .ok()
        .filter(byte_stack_core::proc::Output::success)?;
    let text = output.stdout_text().trim().to_owned();
    let is_stamp = text.len() == length
        && text
            .bytes()
            .all(|byte| byte.is_ascii_digit() || b"-:".contains(&byte));
    is_stamp.then_some(text)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn iso_stamps_with_and_without_a_zone() {
        assert_eq!(parse_iso("1970-01-01T00:00:00Z"), Some(0.0));
        assert_eq!(parse_iso("2024-02-29T12:00:00.500Z"), Some(1_709_208_000.5));
        assert_eq!(
            parse_iso("2024-02-29T14:00:00+02:00"),
            Some(1_709_208_000.0)
        );
        assert_eq!(parse_iso("2026-12-31T23:59:59"), Some(1_798_761_599.0));
        for bad in [
            "",
            "yesterday",
            "2026-13-01T00:00:00Z",
            "2026-01-01",
            "2026-01-01T25:00:00Z",
        ] {
            assert_eq!(parse_iso(bad), None, "{bad}");
        }
    }

    #[test]
    fn days_and_dates_are_each_others_reverse() {
        for (date, days) in [
            ((1970, 1, 1), 0),
            ((2000, 2, 29), 11_016),
            ((2026, 12, 30), 20_817),
        ] {
            assert_eq!(days_from_civil(date.0, date.1, date.2), days);
            assert_eq!(civil_from_days(days), date);
        }
    }
}
