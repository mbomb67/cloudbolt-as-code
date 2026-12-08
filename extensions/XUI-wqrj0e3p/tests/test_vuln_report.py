"""
Checks for the compact match report and the measured scanner run (vuln_tools.py, vuln_match.parse_report and
the match stats in vuln_jobs.py and vuln_fleet.py) without CloudBolt or Grype. The stubs and fakes are
those of test_vuln_fleet.py.

    python -B -m unittest discover -s extensions/XUI-wqrj0e3p/tests -p "test_*.py"
"""
import contextlib
import functools
import gzip
import json
import os
import re
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

from test_vuln_fleet import Base, TMP, db, fleet, jobs, make_server, match, repo, store, tools

WORK = os.path.join(TMP, "report-work")

FULL_MATCHES = [
    {"vulnerability": {"id": "CVE-2024-1", "severity": "High", "dataSource": "https://example.test/a",
                       "description": "bulk we do not read", "urls": ["https://example.test/x"],
                       "fix": {"state": "fixed", "versions": ["1.2", "1.10"]},
                       "knownExploited": [{"cve": "cve-2024-1", "vendorProject": "x"}],
                       "epss": [{"cve": "CVE-2024-1", "epss": 0.5, "percentile": 0.9}], "risk": 7.5},
     "relatedVulnerabilities": [{"id": "CVE-2024-1", "knownExploited": [], "epss": [{"epss": 0.7}]},
                                {"id": "GHSA-aaaa", "knownExploited": [{"cve": "CVE-2024-9"}]}],
     "artifact": {"name": "openssl", "version": "3.0", "type": "rpm", "locations": [{"path": "/var/lib/rpm"}],
                  "cpes": ["cpe:2.3:a:x"]}},
    # The same package and vulnerability again at a higher severity: merged.
    {"vulnerability": {"id": "CVE-2024-1", "severity": "Critical", "fix": {"state": "unknown"}},
     "relatedVulnerabilities": [],
     "artifact": {"name": "openssl", "version": "3.0", "type": "rpm", "locations": []}},
    {"vulnerability": {"id": "CVE-2024-2", "severity": "Low", "fix": {"state": "not-fixed", "versions": None},
                       "knownExploited": None, "epss": None, "risk": 1.0},
     "relatedVulnerabilities": None,
     "artifact": {"name": "left-pad", "version": "1.0", "type": "npm",
                  "locations": [{"path": "/app/node_modules/left-pad/package.json"}]}},
    {"vulnerability": {"id": "", "severity": "Low"}, "artifact": {"name": "nameless-vuln"}},   # no id: skipped
]
DESCRIPTOR = {"db": {"status": {"built": "2026-12-01T05:00:00Z", "schemaVersion": "v6"}}}
DISTRO = {"name": "rhel", "version": "9.4", "idLike": ["fedora"]}


def full_document():
    return {"matches": FULL_MATCHES, "distro": DISTRO, "descriptor": DESCRIPTOR}


def report_lines(matches=None, header=True):
    lines = []
    if header:
        lines.append(json.dumps({"kind": "header", "distro": DISTRO, "descriptor": DESCRIPTOR}))
    for item in FULL_MATCHES if matches is None else matches:
        lines.append(json.dumps(item))
    return "\n".join(lines) + "\n"


def write(path, text):
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)


class ParseReportTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="report-", dir=TMP)
        self.path = os.path.join(self.dir, "r.jsonl")

    def test_it_returns_what_parse_grype_returns_on_the_equivalent_document(self):
        write(self.path, report_lines())
        parsed = match.parse_report(self.path)
        self.assertEqual(parsed, match.parse_grype(full_document()))
        first = parsed["matches"][0]
        self.assertEqual((first["severity"], first["kev"], first["epss"], first["fix_version"]),
                         ("Critical", True, 0.7, "1.10"))
        self.assertEqual(parsed["distro"], "rhel 9.4")
        self.assertEqual(parsed["db_built"], "2026-12-01T05:00:00Z")
        self.assertEqual(len(parsed["matches"]), 2)

    def test_it_never_loads_the_whole_file(self):
        write(self.path, report_lines())
        with mock.patch.object(json, "load", side_effect=AssertionError("json.load was called")):
            self.assertEqual(len(match.parse_report(self.path)["matches"]), 2)

    def test_a_line_that_is_not_json_is_a_value_error_with_a_short_message(self):
        write(self.path, report_lines()[:-1] + "\n{not json\n")
        with self.assertRaises(ValueError) as caught:
            match.parse_report(self.path)
        self.assertEqual(str(caught.exception), "Line 6 of the report is not JSON.")

    def test_blank_lines_are_skipped(self):
        write(self.path, "\n" + report_lines().replace("\n", "\n\n"))
        self.assertEqual(match.parse_report(self.path), match.parse_grype(full_document()))

    def test_a_report_without_a_header_is_no_report(self):
        write(self.path, report_lines(header=False))
        with self.assertRaises(match.NoReport):
            match.parse_report(self.path)
        write(self.path, "")
        with self.assertRaises(match.NoReport):
            match.parse_report(self.path)

    def test_a_line_that_is_not_an_object_is_ignored(self):
        write(self.path, report_lines() + "[1, 2]\n")
        self.assertEqual(match.parse_report(self.path), match.parse_grype(full_document()))


class TemplateTests(unittest.TestCase):
    def test_it_is_written_with_go_delimiters_and_balanced(self):
        text = tools.REPORT_TEMPLATE
        self.assertNotIn("[[", text)
        self.assertNotIn("]]", text)
        self.assertEqual(text.count("{" + "{"), text.count("}" + "}"))
        self.assertEqual(len(re.findall(r"\{\{-? range ", text)), len(re.findall(r"\{\{-? end ", text)))
        self.assertTrue(text.startswith("{" + "{- toRawJson"))

    def test_it_prints_the_header_and_only_the_fields_the_parser_reads(self):
        text = tools.REPORT_TEMPLATE
        for needle in ('"kind" "header"', '.Distro', '.Descriptor.DB', '.Matches',
                       '.Vulnerability.ID', '.Vulnerability.Severity', '.Vulnerability.DataSource',
                       '.Vulnerability.Fix.State', '.Vulnerability.Fix.Versions', '.Vulnerability.Risk',
                       '.CVE', '.EPSS', '.RelatedVulnerabilities', '.RealPath',
                       '.Artifact.Name', '.Artifact.Version', '.Artifact.Type', '.Artifact.Locations'):
            self.assertIn(needle, text)
        # Never a whole Grype record (descriptions, CVSS, URLs are the bulk this report leaves out).
        self.assertNotIn("toRawJson $m", text)
        self.assertNotIn("toRawJson .Vulnerability", text)

    def test_one_line_per_match(self):
        # Every action trims its whitespace except the one newline printed after each record.
        text = tools.REPORT_TEMPLATE
        self.assertEqual(text.count("\n"), len(text.splitlines()))
        self.assertTrue(text.rstrip().endswith("{" + "{ end -" + "}}"))


class EnvTests(Base):
    def test_the_match_has_a_go_memory_limit_and_the_database_update_has_none(self):
        with mock.patch.object(tools, "_prepare_dirs"), mock.patch.object(tools, "_proxy_and_cert_env", return_value={}):
            self.assertEqual(tools._grype_env(True)["GOMEMLIMIT"], "1GiB")
            self.assertNotIn("GOMEMLIMIT", tools._grype_env(False))


class MatchTests(Base):
    def setUp(self):
        super().setUp()
        os.makedirs(WORK, exist_ok=True)
        self.dir = tempfile.mkdtemp(prefix="match-", dir=TMP)
        self.sbom = os.path.join(self.dir, "list.gz")
        self.doc = {"distro": {"id": "rhel"}, "artifacts": [{"name": "a", "type": "rpm"}]}
        with gzip.open(self.sbom, "wb") as handle:
            handle.write(json.dumps(self.doc).encode())
        self.out = os.path.join(self.dir, "out.jsonl")
        self.grype = os.path.join(self.dir, "grype")
        write(self.grype, "x")
        self.calls = []
        self.exit = None
        self.run_error = None

    def fake_run(self, argv, env, timeout, what, stdout=None, memory=None):
        if memory is not None:
            memory.update({"anon_kb": 102400, "file_kb": 307200})
        template = argv[argv.index("--template") + 1]
        plain = argv[1][len("sbom:"):]
        with open(template, encoding="utf-8") as handle:
            template_text = handle.read()
        with open(plain, encoding="utf-8") as handle:
            plain_text = handle.read()
        self.calls.append({"argv": list(argv), "env": env, "timeout": timeout, "what": what, "stdout": stdout,
                           "template": template_text, "plain": plain_text})
        if self.run_error:
            raise self.run_error
        write(argv[argv.index("--file") + 1], "{}\n")
        return 204800

    def run_match(self, fold=None):
        patches = [
            mock.patch.object(store, "WORK_DIR", WORK),
            mock.patch.object(store, "GRYPE_DB_DIR", os.path.join(self.dir, "db")),
            mock.patch.object(tools, "_is_root", return_value=False),
            mock.patch.object(tools, "_locked", lambda exclusive: contextlib.nullcontext()),
            mock.patch.object(tools, "grype_path", return_value=self.grype),
            mock.patch.object(tools, "_run_measured", side_effect=self.fake_run),
            mock.patch.object(store, "own", lambda *a, **k: None),
        ]
        if fold is not None:
            patches.append(mock.patch.object(tools.vuln_fold, "fold_sbom", side_effect=fold))
        with contextlib.ExitStack() as stack:
            for patcher in patches:
                stack.enter_context(patcher)
            return tools.match(self.sbom, self.out)

    def leftovers(self):
        return sorted(os.listdir(WORK))

    def test_the_command_the_environment_and_the_files(self):
        before = self.leftovers()
        stats = self.run_match(fold=lambda doc: (doc, {"groups": []}))
        call = self.calls[0]
        argv = call["argv"]
        self.assertEqual(argv[0], self.grype)
        self.assertTrue(argv[1].startswith("sbom:" + WORK))
        template, report = argv[argv.index("--template") + 1], argv[argv.index("--file") + 1]
        self.assertEqual(argv[2:6], ["-o", "template", "--template", template])
        self.assertEqual(argv[6:], ["--file", report, "-q"])
        self.assertEqual(argv.count("-q"), 1)
        self.assertEqual(call["env"]["GOMEMLIMIT"], "1GiB")
        self.assertEqual((call["timeout"], call["what"], call["stdout"]),
                         (tools.MATCH_TIMEOUT, tools.MATCH_WHAT, tools.subprocess.DEVNULL))
        self.assertEqual(call["template"], tools.REPORT_TEMPLATE)
        self.assertEqual(call["plain"], json.dumps(self.doc, separators=(",", ":")))
        # The template, the plain copy and the scanner's file are gone; the report is where the caller asked.
        self.assertEqual(self.leftovers(), before)
        self.assertTrue(os.path.isfile(self.out))
        self.assertFalse(os.path.exists(report))
        self.assertEqual(stats["plan"], {"groups": []})
        self.assertEqual((stats["peak_kb"], stats["report_bytes"]), (204800, os.path.getsize(self.out)))
        self.assertEqual((stats["anon_kb"], stats["file_kb"]), (102400, 307200))
        self.assertIsInstance(stats["seconds"], float)

    def test_the_folded_list_is_what_the_scanner_reads_and_the_plan_comes_back(self):
        plan = {"groups": [{"name": "cloudbolt-fold-1", "type": "rpm", "members": [["a", "1"]]}]}

        def fold(doc):
            doc["artifacts"].append({"name": "cloudbolt-fold-1"})
            return doc, plan

        stats = self.run_match(fold=fold)
        self.assertEqual(json.loads(self.calls[0]["plain"])["artifacts"][-1], {"name": "cloudbolt-fold-1"})
        self.assertEqual(stats["plan"], plan)

    def test_a_folding_failure_matches_the_original_list_with_an_empty_plan(self):
        def fold(doc):
            doc["artifacts"].clear()      # damaged before it fails
            raise RuntimeError("boom")

        stats = self.run_match(fold=fold)
        self.assertEqual(json.loads(self.calls[0]["plain"]), self.doc)
        self.assertEqual(stats["plan"], {"groups": []})

    def test_a_list_over_the_size_limit_is_refused_and_leaves_nothing_behind(self):
        before = self.leftovers()
        with mock.patch.object(match, "MAX_SBOM_BYTES", 10):
            with self.assertRaises(tools.ToolError) as caught:
                self.run_match()
        self.assertEqual(caught.exception.public, "The software list is larger than the limit.")
        self.assertEqual(self.calls, [])
        self.assertEqual(self.leftovers(), before)

    def test_an_unreadable_list_is_refused(self):
        write(self.sbom, "not gzip")
        with self.assertRaises(tools.ToolError) as caught:
            self.run_match()
        self.assertEqual(caught.exception.public, "The stored software list could not be read.")

    def test_a_scanner_error_cleans_up(self):
        before = self.leftovers()
        self.run_error = tools.ToolError("The vulnerability match failed (exit code 2).")
        with self.assertRaises(tools.ToolError):
            self.run_match()
        self.assertEqual(self.leftovers(), before)
        self.assertFalse(os.path.exists(self.out))

    def test_an_empty_report_is_no_report(self):
        def empty(argv, *a, **k):
            write(argv[argv.index("--file") + 1], "")

        with mock.patch.object(self, "fake_run", empty):
            with self.assertRaises(tools.ToolError) as caught:
                self.run_match()
        self.assertEqual(caught.exception.public, "The scanner produced no report.")

    def test_a_missing_scanner_program_is_reported(self):
        os.unlink(self.grype)
        with self.assertRaises(tools.ToolError) as caught:
            self.run_match()
        self.assertIn("The scanner program is not installed", caught.exception.public)


class FakeProc:
    def __init__(self, status, err=b"", block=None):
        self.pid = 4242
        self.returncode = None
        self.status = status
        self.err = err
        self.block = block
        self.killed = threading.Event()

    def kill(self):
        self.killed.set()

    def wait(self):
        raise AssertionError("Popen.wait was called after wait4 reaped the process")


class MeasuredRunTests(Base):
    def setUp(self):
        super().setUp()
        os.makedirs(WORK, exist_ok=True)
        self.popen_args = None
        self.rusage = types.SimpleNamespace(ru_maxrss=123456)

    def run_it(self, proc, timeout=60, what=None, wait_error=None):
        def popen(argv, **kwargs):
            self.popen_args = (argv, kwargs)
            if proc.err:
                kwargs["stderr"].write(proc.err)
                kwargs["stderr"].flush()
            return proc

        def wait4(pid, options):
            if wait_error:
                raise wait_error
            if proc.block:
                proc.killed.wait(5)
            return pid, proc.status, self.rusage

        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(store, "WORK_DIR", WORK))
            stack.enter_context(mock.patch.object(tools, "_is_root", return_value=False))
            stack.enter_context(mock.patch.object(tools.subprocess, "Popen", side_effect=popen))
            stack.enter_context(mock.patch.object(os, "wait4", wait4, create=True))
            stack.enter_context(mock.patch.object(os, "waitstatus_to_exitcode", lambda status: status))
            return tools._run_measured(["grype", "a", "b"], {"A": "1"}, timeout, what or tools.MATCH_WHAT,
                                       stdout=tools.subprocess.DEVNULL)

    def error_of(self, proc, **kwargs):
        with self.assertRaises(tools.ToolError) as caught:
            self.run_it(proc, **kwargs)
        return caught.exception

    def test_wait4_reaps_and_its_ru_maxrss_is_not_the_peak(self):
        proc = FakeProc(0)
        with mock.patch.object(tools, "_status_kb", return_value=None):
            self.assertIsNone(self.run_it(proc))     # nothing sampled: unknown, not wait4's 123456
        self.assertEqual(proc.returncode, 0)     # set, so Popen never waits again
        argv, kwargs = self.popen_args
        self.assertEqual(argv, ["grype", "a", "b"])
        self.assertEqual(kwargs["env"], {"A": "1"})
        self.assertIs(kwargs["stdin"], tools.subprocess.DEVNULL)
        self.assertIs(kwargs["stdout"], tools.subprocess.DEVNULL)
        self.assertNotIn("user", kwargs)

    def test_the_run_is_sampled_for_its_own_memory_and_its_file_pages(self):
        samples = iter([{"hwm_kb": 1100, "anon_kb": 1000, "file_kb": 50},
                        {"hwm_kb": 5000, "anon_kb": 3000, "file_kb": 2000},
                        {"hwm_kb": 6000, "anon_kb": 2000, "file_kb": 4000}])
        memory = {}

        def wait4(pid, options):
            time.sleep(0.25)
            return pid, 0, self.rusage

        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(store, "WORK_DIR", WORK))
            stack.enter_context(mock.patch.object(tools, "_is_root", return_value=False))
            stack.enter_context(mock.patch.object(tools.subprocess, "Popen", return_value=FakeProc(0)))
            stack.enter_context(mock.patch.object(os, "wait4", wait4, create=True))
            stack.enter_context(mock.patch.object(os, "waitstatus_to_exitcode", lambda status: status))
            stack.enter_context(mock.patch.object(tools, "_status_kb", lambda pid: next(samples, None)))
            stack.enter_context(mock.patch.object(tools, "_sample_memory", functools.partial(
                tools._sample_memory, interval=0.05)))
            peak = tools._run_measured(["grype"], {}, 60, tools.MATCH_WHAT, memory=memory)
        # The peak is the scanner's own high-water mark, never wait4's ru_maxrss (123456 here), which carries the
        # parent's high-water mark through fork and exec.
        self.assertEqual(peak, 6000)
        self.assertEqual(memory, {"hwm_kb": 6000, "anon_kb": 3000, "file_kb": 4000})

    def test_status_fields_are_read_from_proc(self):
        path = os.path.join(WORK, "status")
        write(path, "Name:\tgrype\nVmHWM:\t  9500 kB\nVmRSS:\t  9000 kB\nRssAnon:\t  7000 kB\nRssFile:\t  1900 kB\n"
                    "RssShmem:\t 0 kB\n")
        with mock.patch.object(tools, "PROC_STATUS", path):  # no braces in the path, so format(pid) leaves it as it is
            self.assertEqual(tools._status_kb(1), {"hwm_kb": 9500, "anon_kb": 7000, "file_kb": 1900})
        with mock.patch.object(tools, "PROC_STATUS", os.path.join(WORK, "missing-{}")):
            self.assertIsNone(tools._status_kb(1))

    def test_a_peak_of_zero_is_none(self):
        with mock.patch.object(tools, "_status_kb", return_value={"hwm_kb": 0}):
            self.assertIsNone(self.run_it(FakeProc(0)))

    def test_signal_9_is_the_out_of_memory_message(self):
        self.assertEqual(self.error_of(FakeProc(-9)).public, tools.OUT_OF_MEMORY)

    def test_another_signal_is_named_and_a_signal_outside_the_match_does_not_blame_the_memory(self):
        self.assertEqual(self.error_of(FakeProc(-11)).public, "The scanner was stopped by signal 11.")
        self.assertEqual(self.error_of(FakeProc(-9), what="The database update").public,
                         "The database update was stopped by signal 9.")

    def test_a_non_zero_exit_keeps_its_message_and_the_error_tail(self):
        error = self.error_of(FakeProc(2, err=b"database is locked https://user:pw@host/x\n"))
        self.assertEqual(error.public, "The vulnerability match failed (exit code 2).")
        self.assertIn("database is locked", error.detail)
        self.assertNotIn("pw@host", error.detail)

    def test_a_scanner_that_runs_too_long_is_stopped_with_the_same_message(self):
        error = self.error_of(FakeProc(-9, block=True), timeout=0.05)
        self.assertEqual(error.public, "The vulnerability match took longer than 1 minutes and was stopped.")
        self.assertTrue(error.detail.startswith("timeout after 0.05s: grype a b"))

    def test_a_program_that_cannot_start_is_reported(self):
        with mock.patch.object(tools.subprocess, "Popen", side_effect=FileNotFoundError("no grype")), \
                mock.patch.object(store, "WORK_DIR", WORK), mock.patch.object(tools, "_is_root", return_value=False):
            with self.assertRaises(tools.ToolError) as caught:
                tools._run_measured(["grype"], {}, 60, tools.MATCH_WHAT)
        self.assertEqual(caught.exception.public, "The vulnerability match could not be started.")

    def test_the_stderr_file_is_removed_and_it_is_not_a_pipe(self):
        before = sorted(os.listdir(WORK))
        self.run_it(FakeProc(0, err=b"noise"))
        self.assertEqual(sorted(os.listdir(WORK)), before)
        self.assertNotEqual(self.popen_args[1]["stderr"], tools.subprocess.PIPE)

    def test_the_service_account_identity_is_used_as_root(self):
        with mock.patch.object(tools, "_service_identity", return_value={"user": 5, "group": 6, "extra_groups": []}), \
                mock.patch.object(store, "own", lambda *a, **k: None):
            self.run_it(FakeProc(0))
        self.assertEqual(self.popen_args[1]["user"], 5)
        self.assertEqual(self.popen_args[1]["extra_groups"], [])


class ScanJobStatsTests(Base):
    """The scan job's message and outputs carry the match time and memory, and whether the findings changed."""

    def run_scan(self, stats, row):
        parsed = {"matches": [{"severity": "High", "sev_rank": 3, "cves": [{"cve": "CVE-1", "kev": False}],
                               "vuln_id": "CVE-1", "fix_version": "", "pkg_name": "p", "pkg_version": "1",
                               "pkg_type": "rpm", "path": "", "fix_state": "unknown", "kev": False, "epss": None,
                               "risk": None, "data_source": ""}],
                  "distro": "d", "db_built": "b"}
        if stats is not None:
            parsed["stats"] = stats
        server = make_server()
        server.id = 7
        patches = [
            mock.patch.object(jobs, "is_windows", return_value=False),
            mock.patch.object(jobs, "build_script", return_value="#!/bin/sh"),
            mock.patch.object(jobs, "_execute", return_value="out"),
            mock.patch.object(jobs, "parse_output", return_value={"notes": [], "held": False, "reason": "", "done": True,
                                                                  "summary": ""}),
            mock.patch.object(repo, "inventory_path", return_value="/lists/7.gz"),
            mock.patch.object(jobs.vuln_match, "sbom_facts", return_value={"packages": 12}),
            mock.patch.object(jobs, "_progress"),
            mock.patch.object(store, "WORK_DIR", WORK),
            mock.patch.object(store, "ensure_dir", lambda path: os.makedirs(path, exist_ok=True)),
            mock.patch.object(jobs, "match_and_parse", return_value=parsed),
            mock.patch.object(tools, "status", return_value={"db": {"built": "b"}}),
            mock.patch.object(db, "replace_server", create=True, return_value=row),
            mock.patch.object(jobs, "_snapshot", return_value={"server_id": 7}),
            mock.patch.object(repo, "prune", create=True),
            mock.patch.object(store, "record_scan", create=True),
            mock.patch.object(jobs, "add_server_event"),
        ]
        cfg = {"timeout_min": 1}
        with contextlib.ExitStack() as stack:
            for patcher in patches:
                stack.enter_context(patcher)
            return jobs._run(types.SimpleNamespace(id=1), server, "scan1", cfg, "https://up", {}, "tok", False,
                             "2026-12-07T00:00:00Z", None, jobs.store.now_utc())

    def test_message_and_outputs_carry_the_match_time_and_memory(self):
        status, message, error, outputs = self.run_scan({"peak_mb": 412, "seconds": 38, "matches": 1}, {"unchanged": True})
        self.assertEqual(status, "SUCCESS")
        self.assertTrue(message.endswith(" The match took 38 s and up to 412 MB of memory."), message)
        self.assertEqual((outputs["match_peak_mb"], outputs["match_seconds"]), (412, 38))
        self.assertIs(outputs["unchanged"], True)

    def test_the_message_separates_the_scanners_own_memory_from_the_database_pages(self):
        _, message, _, outputs = self.run_scan(
            {"peak_mb": 343, "own_mb": 289, "file_mb": 54, "seconds": 50, "matches": 1}, {"unchanged": True})
        self.assertTrue(message.endswith(
            " The match took 50 s and up to 343 MB of memory (289 MB of it the scanner's own, 54 MB database file "
            "pages)."), message)
        self.assertEqual((outputs["match_own_mb"], outputs["match_file_mb"]), (289, 54))

    def test_the_memory_clause_is_left_out_when_the_peak_is_unknown(self):
        _, message, _, outputs = self.run_scan({"peak_mb": None, "seconds": 9, "matches": 1}, {"unchanged": False})
        self.assertTrue(message.endswith(" The match took 9 s."), message)
        self.assertNotIn("MB", message)
        self.assertIsNone(outputs["match_peak_mb"])
        self.assertIs(outputs["unchanged"], False)

    def test_a_row_without_the_flag_is_changed_and_a_non_dict_row_has_no_key(self):
        _, _, _, outputs = self.run_scan({"peak_mb": 1, "seconds": 1, "matches": 1}, {})
        self.assertIs(outputs["unchanged"], False)
        _, _, _, outputs = self.run_scan({"peak_mb": 1, "seconds": 1, "matches": 1}, None)
        self.assertNotIn("unchanged", outputs)
