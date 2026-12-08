# Cloud Quota Guard request counters

This integration explicitly offers its own active HTTP sessions through
`entry.runtime_data.quota_guard_sessions`. Cloud Quota Guard discovers that
interface after install or reload and counts requests sent by this Home Assistant
instance. A cached result is not a request. Partial-day counts are labelled as such;
provider-wide usage and quota limits cannot be inferred from them.

No Quota Guard dependency is required. The interface does not initiate requests,
copy credentials, read response bodies or change normal integration scheduling.
Closed or replaced sessions disappear from the interface. Without Quota Guard,
normal integration behavior is unchanged. Cutoff is configured separately and
stays off unless explicitly enabled in Quota Guard.

This support is shipped in the integration source and release, so updates from
this repository retain it. No local patch needs to be reapplied.
