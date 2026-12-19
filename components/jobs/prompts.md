# System

## started_there
Jobs started there that still run: {jobs}. Their notices come here, each saying it started on a part left behind.

## means
A background job{started} runs a command while you work on other steps. You can inspect its output or stop it with job.

# Tools

## job
List background jobs or get one job’s status and output since your last look. A running job continues across turns until it finishes or you stop it.

- `id` (string, optional): The job's id, e.g. job-3f9a2c
- `stop` (boolean, optional): Stop the job
- `wait_seconds` (number, optional): With id, wait up to 0–3600 seconds for completion before reading output. Default 0 checks immediately. A timeout leaves the job running.

# Notices

## running
<notice from="job">
These background jobs are still running: {jobs}.
</notice>
