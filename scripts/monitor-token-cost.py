#!/usr/bin/env python3
"""Measure what share of Claude Code tokens went on keeping `iac monitor` armed.

Reads every Claude Code transcript under the projects directory, on this
machine and on each ssh host given, and attributes each model request to the
message that started its turn:

  expiry        the 30 minute Monitor expiry notice (the turn re-arms it)
  message-wake  an iac message delivered by the Monitor tool
  once-wake     a background `iac monitor --once` exiting (message or re-arm)
  other         everything else

usage: monitor-token-cost.py [--projects DIR] [--json] [ssh-host ...]
"""

import argparse
import collections
import glob
import json
import os
import re
import subprocess
import sys

INPUT_PRICE_WEIGHT = 1.0
CACHE_WRITE_FIVE_MINUTE_PRICE_WEIGHT = 1.25
CACHE_WRITE_ONE_HOUR_PRICE_WEIGHT = 2.0
CACHE_READ_PRICE_WEIGHT = 0.1
OUTPUT_PRICE_WEIGHT = 5.0

SKIPPED_RECORD_PREFIX = '{"type":"api-request'
TASK_ID_IN_TOOL_RESULT = re.compile(r"(?:task |ID: )(\w+)")
TASK_ID_IN_NOTIFICATION = re.compile(r"<task-id>(\w+)</task-id>")
RECENT_DAY_COUNT = 7
# Two 30 minute expiries in a row mean the session sat idle past the one hour cache.
EXPIRY_RUN_LENGTH_THAT_OUTLIVES_CACHE = 2


def find_projects_directory():
    config_directory = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
    return os.path.join(config_directory, "projects")


def get_text_of_user_content(content):
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    if any(block.get("type") == "tool_result" for block in content if isinstance(block, dict)):
        return ""
    return "".join(block.get("text", "") for block in content if isinstance(block, dict))


def get_text_of_tool_result(block):
    content = block.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(part.get("text", "") for part in content if isinstance(part, dict))
    return ""


def classify_iac_tool_use(block):
    tool_input = block.get("input") or {}
    command = str(tool_input.get("command", ""))
    if "iac monitor" not in command:
        return None
    if block.get("name") == "Monitor":
        return "monitor"
    if block.get("name") == "Bash" and tool_input.get("run_in_background"):
        return "once"
    return None


def is_notification_from_iac_monitor(text, kinds):
    return "monitor" in kinds or ("Monitor expired" in text and "iac" in text.lower())


def classify_turn_trigger(text, kind_by_task_id):
    if "<task-notification>" not in text:
        return "other"
    kinds = {kind_by_task_id.get(task_id) for task_id in TASK_ID_IN_NOTIFICATION.findall(text)}
    is_expiry = "Monitor expired" in text
    if is_notification_from_iac_monitor(text, kinds):
        return "expiry" if is_expiry else "message-wake"
    if "once" in kinds:
        return "once-wake"
    return "other-monitor-expiry" if is_expiry else "other"


def get_dictionary_blocks(content):
    if not isinstance(content, list):
        return []
    return [block for block in content if isinstance(block, dict)]


def count_context_tokens(usage):
    return (
        usage.get("input_tokens", 0)
        + usage.get("cache_creation_input_tokens", 0)
        + usage.get("cache_read_input_tokens", 0)
    )


def parse_message_record(line):
    if line.startswith(SKIPPED_RECORD_PREFIX):
        return None
    try:
        record = json.loads(line)
    except ValueError:
        return None
    if isinstance(record, dict) and isinstance(record.get("message"), dict):
        return record
    return None


def calculate_weighted_tokens(usage):
    cache_write = usage.get("cache_creation") or {}
    one_hour_write = cache_write.get("ephemeral_1h_input_tokens", 0)
    five_minute_write = usage.get("cache_creation_input_tokens", 0) - one_hour_write
    return (
        usage.get("input_tokens", 0) * INPUT_PRICE_WEIGHT
        + five_minute_write * CACHE_WRITE_FIVE_MINUTE_PRICE_WEIGHT
        + one_hour_write * CACHE_WRITE_ONE_HOUR_PRICE_WEIGHT
        + usage.get("cache_read_input_tokens", 0) * CACHE_READ_PRICE_WEIGHT
        + usage.get("output_tokens", 0) * OUTPUT_PRICE_WEIGHT
    )


class ExpiryRun:
    """Consecutive expiry turns: a stretch where the session only re-armed."""

    def __init__(self):
        self.turn_count = 0
        self.weighted_tokens = 0.0
        self.context_tokens_at_resume = 0
        self.counted_request_ids = set()

    def to_row(self):
        return [self.turn_count, self.weighted_tokens, self.context_tokens_at_resume]


class TranscriptReader:
    """Walks one transcript and files its turns and requests into a TranscriptScan."""

    def __init__(self, scan, session_name):
        self.scan = scan
        self.session_name = session_name
        self.kind_by_tool_use_id = {}
        self.kind_by_task_id = {}
        self.category = "other"
        self.open_expiry_run = None
        self.expiry_run_by_first_turn_id = {}

    def read_record(self, record):
        if record.get("type") == "user":
            self.read_user_record(record)
        elif record.get("type") == "assistant":
            self.read_assistant_record(record)

    def read_user_record(self, record):
        content = record["message"].get("content")
        self.remember_task_ids_of_iac_tools(content)
        text = get_text_of_user_content(content)
        if text:
            self.start_turn(record, text)

    def read_assistant_record(self, record):
        message = record["message"]
        self.remember_iac_tool_uses(message.get("content"))
        usage = message.get("usage")
        request_id = record.get("requestId") or message.get("id")
        if isinstance(usage, dict) and request_id:
            self.count_request(request_id, record, usage)

    def remember_task_ids_of_iac_tools(self, content):
        for block in get_dictionary_blocks(content):
            kind = self.kind_by_tool_use_id.get(block.get("tool_use_id"))
            found = TASK_ID_IN_TOOL_RESULT.search(get_text_of_tool_result(block))
            if kind and found:
                self.kind_by_task_id[found.group(1)] = kind

    def remember_iac_tool_uses(self, content):
        for block in get_dictionary_blocks(content):
            kind = classify_iac_tool_use(block) if block.get("type") == "tool_use" else None
            if kind:
                self.kind_by_tool_use_id[block.get("id")] = kind

    def file_expiry_runs(self):
        for turn_id, run in self.expiry_run_by_first_turn_id.items():
            self.scan.expiry_run_by_first_turn_id[turn_id] = run.to_row()

    def start_turn(self, record, text):
        is_after_expiry = self.category == "expiry"
        self.category = classify_turn_trigger(text, self.kind_by_task_id)
        turn_id = record.get("uuid") or f"{self.session_name}:{len(self.scan.turn_by_id)}"
        self.scan.turn_by_id[turn_id] = [self.category, is_after_expiry]
        if self.category != "expiry":
            return
        if not is_after_expiry:
            self.open_expiry_run = ExpiryRun()
            self.expiry_run_by_first_turn_id[turn_id] = self.open_expiry_run
        self.open_expiry_run.turn_count += 1

    def count_request(self, request_id, record, usage):
        weighted_tokens = calculate_weighted_tokens(usage)
        self.scan.request_by_id[request_id] = [
            self.category,
            str(record.get("timestamp", ""))[:10],
            usage.get("input_tokens", 0),
            usage.get("cache_creation_input_tokens", 0),
            usage.get("cache_read_input_tokens", 0),
            usage.get("output_tokens", 0),
            weighted_tokens,
        ]
        run = self.open_expiry_run
        if run is None or request_id in run.counted_request_ids:
            return
        run.counted_request_ids.add(request_id)
        if self.category == "expiry":
            run.weighted_tokens += weighted_tokens
        else:
            run.context_tokens_at_resume = count_context_tokens(usage)
            self.open_expiry_run = None


class TranscriptScan:
    def __init__(self):
        self.request_by_id = {}
        self.turn_by_id = {}
        self.expiry_run_by_first_turn_id = {}
        self.sessions_with_iac_monitor = set()
        self.transcripts = set()

    def scan_transcript(self, path):
        session_name = os.path.basename(path)
        self.transcripts.add(session_name)
        reader = TranscriptReader(self, session_name)
        with open(path, errors="replace") as transcript:
            for line in transcript:
                record = parse_message_record(line)
                if record is not None:
                    reader.read_record(record)
        reader.file_expiry_runs()
        if reader.kind_by_tool_use_id:
            self.sessions_with_iac_monitor.add(session_name)

    def merge(self, other):
        self.request_by_id.update(other.request_by_id)
        self.turn_by_id.update(other.turn_by_id)
        self.expiry_run_by_first_turn_id.update(other.expiry_run_by_first_turn_id)
        self.sessions_with_iac_monitor |= other.sessions_with_iac_monitor
        self.transcripts |= other.transcripts

    def to_json(self):
        return {
            "requests": self.request_by_id,
            "turns": self.turn_by_id,
            "expiry_runs": self.expiry_run_by_first_turn_id,
            "sessions_with_iac_monitor": sorted(self.sessions_with_iac_monitor),
            "transcripts": sorted(self.transcripts),
        }

    @staticmethod
    def from_json(data):
        scan = TranscriptScan()
        scan.request_by_id = data["requests"]
        scan.turn_by_id = data["turns"]
        scan.expiry_run_by_first_turn_id = data["expiry_runs"]
        scan.sessions_with_iac_monitor = set(data["sessions_with_iac_monitor"])
        scan.transcripts = set(data["transcripts"])
        return scan


def scan_projects_directory(projects_directory):
    scan = TranscriptScan()
    pattern = os.path.join(projects_directory, "**", "*.jsonl")
    for path in glob.glob(pattern, recursive=True):
        scan.scan_transcript(path)
    return scan


def scan_ssh_host(host):
    with open(os.path.abspath(__file__), "rb") as script:
        completed = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", host, "python3 - --json"],
            stdin=script,
            capture_output=True,
            check=False,
        )
    if completed.returncode != 0:
        sys.stderr.write(f"{host}: {completed.stderr.decode(errors='replace')}\n")
        return None
    return TranscriptScan.from_json(json.loads(completed.stdout))


def print_share_table(title, scan, is_day_included):
    raw = collections.Counter()
    weighted = collections.Counter()
    requests = collections.Counter()
    for category, day, input_tokens, cache_write, cache_read, output, cost in (
        scan.request_by_id.values()
    ):
        if not is_day_included(day):
            continue
        raw[category] += input_tokens + cache_write + cache_read + output
        weighted[category] += cost
        requests[category] += 1
    raw_total = sum(raw.values()) or 1
    weighted_total = sum(weighted.values()) or 1
    print(f"  {title}: {raw_total / 1e9:.2f}B tokens")
    for category in sorted(raw, key=raw.get, reverse=True):
        print(
            f"    {category:<22}{requests[category]:>9} requests"
            f"{100 * raw[category] / raw_total:>8.2f}% of tokens"
            f"{100 * weighted[category] / weighted_total:>8.2f}% of cost"
        )


def print_cache_keepalive_estimate(scan):
    """Re-arming every 30 minutes also keeps the prompt cache warm. Without it, a
    session resumed after an hour idle re-writes its whole context to the cache."""
    cost_of_expiry_turns = 0.0
    cost_of_cold_resumes_avoided = 0.0
    never_resumed_run_count = 0
    extra_weight_of_cold_resume = CACHE_WRITE_ONE_HOUR_PRICE_WEIGHT - CACHE_READ_PRICE_WEIGHT
    for run_length, run_cost, context_at_resume in scan.expiry_run_by_first_turn_id.values():
        cost_of_expiry_turns += run_cost
        if context_at_resume == 0:
            never_resumed_run_count += 1
        elif run_length >= EXPIRY_RUN_LENGTH_THAT_OUTLIVES_CACHE:
            cost_of_cold_resumes_avoided += context_at_resume * extra_weight_of_cold_resume
    total_cost = sum(row[6] for row in scan.request_by_id.values()) or 1
    print(f"  idle stretches: {len(scan.expiry_run_by_first_turn_id)}, of which "
          f"{never_resumed_run_count} ended with the session never used again")
    print(f"  expiry turns cost {100 * cost_of_expiry_turns / total_cost:.2f}% of all cost; "
          f"the warm cache they kept saved {100 * cost_of_cold_resumes_avoided / total_cost:.2f}%; "
          f"net {100 * (cost_of_expiry_turns - cost_of_cold_resumes_avoided) / total_cost:.2f}%")


def print_report(name, scan):
    days = sorted({row[1] for row in scan.request_by_id.values() if row[1]})
    expiry_days = sorted(row[1] for row in scan.request_by_id.values() if row[0] == "expiry")
    turns = collections.Counter(category for category, _ in scan.turn_by_id.values())
    back_to_back_expiry_turn_count = sum(
        1
        for category, is_after_expiry in scan.turn_by_id.values()
        if category == "expiry" and is_after_expiry
    )
    print(f"\n{name}: {len(scan.transcripts)} transcripts, "
          f"{len(scan.sessions_with_iac_monitor)} armed iac monitor, "
          f"{days[0] if days else '?'} to {days[-1] if days else '?'}")
    print(f"  turns: {dict(turns)}")
    print(f"  expiry turns that followed another expiry turn: "
          f"{back_to_back_expiry_turn_count}")
    print_cache_keepalive_estimate(scan)
    print_share_table("all time", scan, lambda day: True)
    if expiry_days:
        first_expiry_day = expiry_days[0]
        print_share_table(f"since first expiry ({first_expiry_day})", scan,
                          lambda day: day >= first_expiry_day)
    recent_days = set(days[-RECENT_DAY_COUNT:])
    print_share_table(f"last {RECENT_DAY_COUNT} days with activity", scan,
                      lambda day: day in recent_days)


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--projects", default=find_projects_directory())
    parser.add_argument("--json", action="store_true", help="print the raw summary as JSON")
    parser.add_argument("hosts", nargs="*", help="ssh hosts to scan as well")
    arguments = parser.parse_args()

    local_scan = scan_projects_directory(arguments.projects)
    if arguments.json:
        json.dump(local_scan.to_json(), sys.stdout)
        return
    print_report("this machine", local_scan)
    every_machine = TranscriptScan()
    every_machine.merge(local_scan)
    for host in arguments.hosts:
        host_scan = scan_ssh_host(host)
        if host_scan is not None:
            print_report(host, host_scan)
            every_machine.merge(host_scan)
    if arguments.hosts:
        print_report("all machines, each request counted once", every_machine)


if __name__ == "__main__":
    main()
