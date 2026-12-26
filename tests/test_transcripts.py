#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""transcripts.py: prices, token totals, web calls, agent states.

Run:
    python -m unittest tests.test_transcripts
    # or directly:
    python tests/test_transcripts.py
"""

import sys
import pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

import tests  # noqa: F401  (private temp folder: before the modules under test)

import json
import os
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import monitor
import transcripts
from shared import _ANSI_RE

OPUS = "claude-opus-5-5"  # $4 input, $20 output, $0.20 cache read, $5 / $8 cache write


def _iso(t):
    return datetime.fromtimestamp(t).astimezone().isoformat()


def _request(mid, t, model=OPUS, content="text", stop=None, **usage):
    return json.dumps({"type": "assistant", "timestamp": _iso(t), "requestId": f"req_{mid}",
                       "entrypoint": "claude-desktop", "cwd": "/work",
                       "message": {"id": mid, "model": model, "usage": usage, "stop_reason": stop,
                                   "content": [{"type": content, "name": "Read"}]}})


def _web(uuid, **result):
    return json.dumps({"type": "user", "uuid": uuid, "timestamp": _iso(time.time()),
                       "message": {"content": [{"type": "tool_result"}]}, "toolUseResult": result})


class _ProjectsCase(unittest.TestCase):

    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = pathlib.Path(td.name).resolve()
        self.proj = self.root / "proj"
        self.proj.mkdir()
        for name, value in (("CLAUDE_PROJECTS_DIR", self.root), ("_CLAUDE_DIR", self.root),
                            ("_SESSION_COST_TTL", 0.0)):
            p = patch.object(transcripts, name, value)
            p.start()
            self.addCleanup(p.stop)
        for cache in (transcripts._SESSION_COST_CACHE, transcripts._usage_files, transcripts._usage_cache,
                      transcripts._desktop_state, transcripts._subagents_cache):
            cache.clear()
            self.addCleanup(cache.clear)

    def write(self, name, *lines, end="\n"):
        path = self.proj / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(lines) + end, encoding="utf-8")
        return path

    def cli_cost(self, path):
        return transcripts._aggregate_session_cost({"session_id": path.stem, "transcript_path": str(path)})

    def desktop(self, path):
        return transcripts.load_desktop_state(path.stem, str(path))[0]


class TestPrices(unittest.TestCase):

    def test_us_only_inference_costs_ten_percent_more(self):
        plain = transcripts._usage_cost(OPUS, None, 1e6, 1e6, 1e6, 2e6, 1e6)
        us = transcripts._usage_cost(OPUS, None, 1e6, 1e6, 1e6, 2e6, 1e6, us_only=True)
        self.assertEqual({k: round(v, 6) for k, v in plain.items()},
                         {"input": 4.0, "output": 20.0, "cache_read": 0.2, "cache_write": 13.0})
        for key, value in plain.items():
            self.assertAlmostEqual(us[key], value * 1.1)

    def test_one_hour_part_never_exceeds_the_cache_writes(self):
        cost = transcripts._usage_cost(OPUS, None, 0, 0, 0, 1e6, 5e6)
        self.assertAlmostEqual(cost["cache_write"], 8.0)

    def test_long_prompt_threshold_counts_cache_reads_and_writes(self):
        for inp, cr, cw, price in ((40_000, 30_000, 30_000, 0.10), (40_000, 30_000, 40_000, 0.50),
                                   (40_000, 70_000, 0, 0.50)):
            cost = transcripts._usage_cost("claude-haiku-5-5", None, inp, 0, cr, cw)
            self.assertAlmostEqual(cost["input"], inp * price / 1e6, msg=f"{inp}+{cr}+{cw}")

    def test_context_windows(self):
        def size(model, requested="", tokens=0):
            return transcripts._desktop_ctx_size({"requested": requested}, model, tokens)

        self.assertEqual(transcripts._model_context_window("claude-sonnet-4-5-20250929"), 200_000)
        self.assertEqual(size("claude-sonnet-4-5"), 200_000)
        self.assertEqual(size("claude-sonnet-4-5", "claude-sonnet-4-5[1m]"), 1_000_000)
        self.assertEqual(size(OPUS, tokens=transcripts.AUTO_COMPACT_WINDOW), transcripts.AUTO_COMPACT_WINDOW)
        self.assertEqual(size(OPUS, tokens=transcripts.AUTO_COMPACT_WINDOW + 1), 1_000_000)


class TestSessionCost(_ProjectsCase):

    def test_us_only_requests_in_cli_and_desktop_sessions(self):
        now = time.time()
        path = self.write("s1.jsonl", _request("a", now, input_tokens=1_000_000, inference_geo="us"),
                          _request("b", now, input_tokens=1_000_000, inference_geo="global"))
        self.assertAlmostEqual(self.cli_cost(path)["cost_total"], 8.4)
        self.assertAlmostEqual(self.desktop(path)["cost"]["total_cost_usd"], 8.4)

    def test_context_percentage_counts_the_whole_prompt(self):
        path = self.write("s1.jsonl", _request("a", time.time(), input_tokens=10_000, output_tokens=5_000,
                                               cache_read_input_tokens=90_000,
                                               cache_creation_input_tokens=100_000))
        data, hist = transcripts.load_desktop_state("s1", str(path))
        self.assertAlmostEqual(data["context_window"]["used_percentage"], 50.0)
        self.assertAlmostEqual(hist[-1]["context_window"]["used_percentage"], 50.0)

    def test_last_request_of_a_desktop_session_uses_its_cache_ttl(self):
        path = self.write("s1.jsonl", _request(
            "a", time.time(), cache_creation_input_tokens=1_000_000,
            cache_creation={"ephemeral_1h_input_tokens": 1_000_000, "ephemeral_5m_input_tokens": 0}))
        plain = _ANSI_RE.sub("", "\n".join(monitor.render_cost_breakdown(self.desktop(path), [], 90, 90)))
        self.assertIn("8.00 $", plain.split("\nCWR ", 1)[1].split("\n", 1)[0])

    def test_web_tool_calls_of_claude_code(self):
        calls = [_web("u1", query="x", searchCount=2, results=[]),
                 _web("u2", url="https://example.com", code=200, codeText="OK"),
                 _web("u2", url="https://example.com", code=200, codeText="OK"),
                 _web("u3", stdout="ls")]
        now = time.time()
        path = self.write("s1.jsonl", _request("a", now, input_tokens=1,
                                               server_tool_use={"web_search_requests": 3}), *calls)
        self.write("s1/subagents/agent-x.jsonl", _request("b", now, input_tokens=1),
                   _web("u4", url="https://example.org", code=200, codeText="OK"), calls[0])
        for cost in (self.cli_cost(path), self.desktop(path)["_session_cost"]):
            self.assertEqual((cost["web_search_requests"], cost["web_fetch_requests"]), (5, 2))

    def test_last_record_without_a_newline_counts(self):
        now = time.time()
        path = self.write("s1.jsonl", _request("a", now, output_tokens=10),
                          _request("b", now, output_tokens=5), end="")
        self.assertEqual(self.cli_cost(path)["output"], 15)

    def test_rewritten_file_is_read_again(self):
        now = time.time()
        path = self.write("s1.jsonl", _request("a", now, output_tokens=10))
        self.assertEqual(self.cli_cost(path)["output"], 10)
        self.write("s1.jsonl", _request("b", now, content="thinking", output_tokens=77),
                   _request("c", now, output_tokens=1))
        self.assertEqual(self.cli_cost(path)["output"], 78)

    def test_oversized_transcript_is_not_read(self):
        path = self.write("s1.jsonl", _request("a", time.time(), output_tokens=10))
        size = path.stat().st_size
        for limit, read in ((size, True), (size - 1, False)):
            transcripts._usage_files.clear()
            transcripts._desktop_state.clear()
            with patch.object(transcripts, "TRANSCRIPT_MAX_BYTES", limit), \
                 patch.object(transcripts, "DESKTOP_TRANSCRIPT_MAX_BYTES", limit):
                self.assertEqual(self.cli_cost(path) is not None, read)
                self.assertEqual(transcripts.load_desktop_state("s1", str(path)) is not None, read)

    def test_file_swapped_before_opening_is_not_read(self):
        path = self.write("s1.jsonl", _request("a", time.time(), output_tokens=10))
        st = path.stat()
        for ino, dev, read in ((st.st_ino, st.st_dev, True), (st.st_ino + 1, st.st_dev, False),
                               (st.st_ino, st.st_dev + 1, False)):
            seen = SimpleNamespace(st_ino=ino, st_dev=dev, st_size=st.st_size, st_mode=st.st_mode)
            fh = transcripts._open_checked(path, seen)
            self.assertEqual(fh is not None, read)
            if fh:
                fh.close()
            models = {}
            transcripts._aggregate_transcript(path, seen, "s1", False, 0, models, set(), {}, {})
            self.assertEqual(bool(models), read)


class TestTokenStats(_ProjectsCase):

    def stats(self, period="all"):
        return transcripts.scan_transcript_stats(period, ttl=0)

    def test_periods_are_whole_local_days(self):
        midnight = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        for period, days in (("7d", 7), ("30d", 30)):
            first = (midnight - timedelta(days=days - 1)).timestamp()
            self.write("s1.jsonl", _request("out", first - 1, output_tokens=1),
                       _request("in", first, output_tokens=10),
                       *[_request(f"d{i}", first + i * 86400 + 43200, output_tokens=100) for i in range(days - 1)],
                       _request("now", time.time(), output_tokens=1000))
            models, overview = self.stats(period)
            self.assertEqual(models[OPUS]["output"], 10 + 100 * (days - 1) + 1000)
            self.assertEqual(len(overview["active_days"]), days)

    def test_forked_session_counts_its_parents_requests_once(self):
        now = time.time()
        shared_part = [_request("a", now, output_tokens=10), _request("b", now, output_tokens=20)]
        self.write("parent.jsonl", *shared_part, _request("c", now, output_tokens=100))
        self.write("fork.jsonl", *shared_part, _request("d", now, output_tokens=1000))
        models, overview = self.stats()
        self.assertEqual((models[OPUS]["output"], models[OPUS]["calls"]), (1130, 4))
        self.assertEqual(sum(overview["daily_tokens"].values()), 1130)
        self.assertEqual(overview["sessions"], 2)

    def test_request_over_midnight_belongs_to_the_day_it_began(self):
        midnight = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        self.write("s1.jsonl", _request("a", midnight - 2, output_tokens=1),
                   _request("a", midnight + 2, output_tokens=7))
        day = datetime.fromtimestamp(midnight - 2).strftime("%Y-%m-%d")
        self.assertEqual(self.stats()[1]["daily_tokens"], {day: 7})

    def test_oversized_file_is_counted_as_skipped(self):
        path = self.write("s1.jsonl", _request("a", time.time(), output_tokens=1))
        with patch.object(transcripts, "TRANSCRIPT_MAX_BYTES", path.stat().st_size - 1):
            models, overview = self.stats()
        self.assertEqual((models, overview["skipped_large"]), ({}, 1))


class TestAgentStates(_ProjectsCase):

    STEP = _request("m1", time.time(), content="tool_use", stop="tool_use", output_tokens=5)
    DONE = _request("m2", time.time(), stop="end_turn", output_tokens=5)
    RESULT = json.dumps({"type": "user", "message": {"content": [{"type": "tool_result"}]}})
    PROMPT = json.dumps({"type": "user", "message": {"content": "Do it"}})
    STOPPED = json.dumps({"type": "user", "message": {"content": [
        {"type": "text", "text": "[Request interrupted by user]"}]}})

    def setUp(self):
        super().setUp()
        self.main = self.write("sess.jsonl", '{"type":"user"}')
        p = patch.object(transcripts, "live_session_ids", return_value={"sess"})
        self.live = p.start()
        self.addCleanup(p.stop)

    def agent(self, name, *lines, age=0.0):
        path = self.write(f"sess/subagents/agent-{name}.jsonl", *lines)
        t = time.time() - age
        os.utime(path, (t, t))
        return path

    def scan(self):
        return transcripts.scan_subagents(str(self.main), ttl=0)

    def is_active(self, *lines, age):
        self.agent("a", *lines, age=age)
        info = self.scan()
        self.assertEqual(info["active"], int(info["agents"][0]["active"]))
        return info["agents"][0]["active"]

    def test_working_agent_stays_active_during_a_long_step(self):
        for lines in ((self.PROMPT, self.STEP), (self.PROMPT, self.STEP, self.RESULT), (self.PROMPT,),
                      (self.DONE, self.PROMPT)):
            self.assertTrue(self.is_active(*lines, age=300))

    def test_finished_agent_is_not_active_at_once(self):
        self.assertFalse(self.is_active(self.PROMPT, self.STEP, self.RESULT, self.DONE, age=0))
        self.assertFalse(self.is_active(self.PROMPT, self.STEP, self.STOPPED, age=0))

    def test_silent_agent_is_given_up(self):
        self.assertTrue(self.is_active(self.STEP, age=transcripts._SUBAGENT_LOST_AFTER - 30))
        self.assertFalse(self.is_active(self.STEP, age=transcripts._SUBAGENT_LOST_AFTER + 30))

    def test_agent_of_a_closed_session(self):
        self.live.return_value = {"other"}
        self.assertFalse(self.is_active(self.STEP, age=300))
        self.assertTrue(self.is_active(self.STEP, age=5))
        self.live.return_value = set()  # no registry: nobody knows
        self.assertTrue(self.is_active(self.STEP, age=300))

    def test_agent_without_a_known_state_needs_a_recent_write(self):
        unknown = _request("m1", time.time(), output_tokens=5)
        self.assertTrue(self.is_active(unknown, age=5))
        self.assertFalse(self.is_active(unknown, age=300))

    def test_oversized_transcript_is_judged_by_its_end(self):
        with patch.object(transcripts, "_SUBAGENT_FILE_MAX", 100):
            self.assertTrue(self.is_active(self.PROMPT, self.STEP, age=300))
            self.assertTrue(self.scan()["agents"][0]["too_large"])
            self.assertFalse(self.is_active(self.PROMPT, self.STEP, self.DONE, age=0))

    def test_over_the_cap_the_newest_agents_are_read(self):
        for i in range(5):
            self.agent(f"n{i}", self.DONE, age=100 - i)
        with patch.object(transcripts, "_SUBAGENT_SCAN_CAP", 2):
            info = self.scan()
        self.assertEqual([a["id"] for a in info["agents"]], ["n4", "n3"])
        self.assertEqual((info["total"], info["not_shown"]), (5, 3))

    def test_modal_shows_the_states(self):
        self.agent("w", self.STEP, age=60)
        self.agent("d", self.DONE, age=60)
        self.scan()
        with patch("monitor._subagents_refresh_async"):
            plain = _ANSI_RE.sub("", "\n".join(monitor.render_agents(
                {"transcript_path": str(self.main)}, 90, 60)))
        self.assertIn("1 active / 2 total", plain)
        self.assertRegex(plain, r"○ d +5 tok")
        self.assertRegex(plain, r"● w +5 tok")


if __name__ == "__main__":
    unittest.main(verbosity=2)
