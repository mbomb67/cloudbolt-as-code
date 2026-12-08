"""
Checks for the source-package folding of the Vulnerabilities XUI, without
CloudBolt (vuln_fold and vuln_match are plain standard library):

    python -B -m unittest discover -s extensions/XUI-wqrj0e3p/tests -p "test_vuln_fold.py"

The package is loaded under a private name so that another test file's stub of
the same extension cannot get in the way.
"""
import copy
import importlib
import json
import os
import sys
import types
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
PKG_DIR = os.path.join(os.path.dirname(HERE), "io_cloudbolt_vulnerabilities")
PKG = "vuln_s_fold_pkg"

_pkg = types.ModuleType(PKG)
_pkg.__path__ = [PKG_DIR]
sys.modules[PKG] = _pkg
vuln_match = importlib.import_module(PKG + ".vuln_match")
vuln_fold = importlib.import_module(PKG + ".vuln_fold")

KERNEL_SRC = "kernel-5.14.0-427.el9.src.rpm"


def rpm(name, version="5.14.0-427.el9", source=KERNEL_SRC, epoch=None, label=None, arch="x86_64",
        metadata_type="rpm-db-entry"):
    meta = {"name": name, "version": version, "epoch": epoch, "architecture": arch, "sourceRpm": source}
    if label is not None:
        meta["modularityLabel"] = label
    return {
        "id": "id-" + name + version, "name": name, "version": version, "type": "rpm",
        "purl": "pkg:rpm/rhel/" + name, "cpes": [{"cpe": "cpe:2.3:a:x:" + name}],
        "locations": [{"path": "/var/lib/rpm/rpmdb.sqlite"}],
        "metadataType": metadata_type, "metadata": meta,
    }


def deb(name, version="6.8.0-1009.9", source="linux-aws", source_version="", metadata_type="dpkg-db-entry"):
    return {
        "id": "id-" + name + version, "name": name, "version": version, "type": "deb",
        "purl": "pkg:deb/ubuntu/" + name, "cpes": [],
        "locations": [{"path": "/var/lib/dpkg/status"}],
        "metadataType": metadata_type,
        "metadata": {"package": name, "source": source, "version": version, "sourceVersion": source_version,
                     "architecture": "amd64"},
    }


def sbom(artifacts, distro="rhel"):
    doc = {"artifacts": artifacts}
    if distro is not None:
        doc["distro"] = {"id": distro, "versionID": "9"}
    return doc


def match(name, version, vuln_id, severity="High", kev=False, fix="", pkg_type="rpm", cves=()):
    rank = vuln_match.sev_rank(severity)
    return {
        "pkg_name": name, "pkg_version": version, "pkg_type": pkg_type, "path": "", "vuln_id": vuln_id,
        "severity": severity, "sev_rank": rank, "fix_state": "fixed" if fix else "unknown", "fix_version": fix,
        "kev": kev, "epss": None, "risk": None, "data_source": "",
        "cves": [{"cve": cve, "kev": exploited} for cve, exploited in cves],
    }


def kernel_family():
    return [rpm("kernel-core"), rpm("kernel-modules"), rpm("kernel-modules-core"), rpm("kernel-tools")]


def by_name(doc, name):
    return [a for a in doc["artifacts"] if a["name"] == name]


class FoldRpmTests(unittest.TestCase):
    def test_kernel_family_folds_into_one_group(self):
        doc = sbom(kernel_family() + [rpm("bash", source="bash-5.1.8-6.el9.src.rpm")])
        first = copy.deepcopy(doc["artifacts"][0])
        out, plan = vuln_fold.fold_sbom(doc)
        self.assertIs(out, doc)
        self.assertEqual(len(plan["groups"]), 1)
        group = plan["groups"][0]
        self.assertEqual(group["type"], "rpm")
        self.assertEqual(group["name"], "cloudbolt-fold-1")
        self.assertEqual(group["members"], [[n, "5.14.0-427.el9"] for n in
                                            ("kernel-core", "kernel-modules", "kernel-modules-core", "kernel-tools")])
        self.assertEqual(len(doc["artifacts"]), 6)  # 5 real + 1 synthetic
        for name in ("kernel-core", "kernel-modules", "kernel-modules-core", "kernel-tools"):
            self.assertEqual(by_name(doc, name)[0]["metadata"]["sourceRpm"], "")
        synthetic = by_name(doc, "cloudbolt-fold-1")[0]
        self.assertEqual(synthetic["purl"], "")
        self.assertEqual(synthetic["cpes"], [])
        self.assertNotEqual(synthetic["id"], first["id"])
        self.assertTrue(synthetic["id"].startswith("cloudbolt-fold-1-"))
        self.assertEqual(synthetic["metadata"]["sourceRpm"], KERNEL_SRC)
        self.assertEqual(synthetic["version"], first["version"])
        self.assertEqual(synthetic["locations"], first["locations"])
        expected = copy.deepcopy(first)
        expected.update({"id": synthetic["id"], "name": "cloudbolt-fold-1", "purl": "", "cpes": []})
        self.assertEqual(synthetic, expected)
        # a deep copy: blanking the members never touched it
        self.assertIsNot(synthetic["metadata"], by_name(doc, "kernel-core")[0]["metadata"])
        # bash has no sibling and is untouched
        self.assertEqual(by_name(doc, "bash")[0]["metadata"]["sourceRpm"], "bash-5.1.8-6.el9.src.rpm")

    def test_kernel_headers_and_kernel_are_untouched(self):
        artifacts = kernel_family() + [rpm("kernel-headers"), rpm("kernel", source=KERNEL_SRC)]
        doc = sbom(artifacts)
        vuln_fold.fold_sbom(doc)
        self.assertEqual(by_name(doc, "kernel-headers")[0]["metadata"]["sourceRpm"], KERNEL_SRC)
        self.assertEqual(by_name(doc, "kernel")[0]["metadata"]["sourceRpm"], KERNEL_SRC)

    def test_kernel_headers_alone_with_a_sibling_is_not_grouped(self):
        doc = sbom([rpm("kernel-headers"), rpm("kernel-core")])
        _, plan = vuln_fold.fold_sbom(doc)
        self.assertEqual(plan, {"groups": []})

    def test_label_release_and_rpm_metadata_split_groups(self):
        family = [rpm("a1", label="x:1"), rpm("a2", label="x:1"), rpm("b1", label="y:2"), rpm("b2", label="y:2"),
                  rpm("c1", version="1-1.el9", source="kernel-5.14.0-428.el9.src.rpm"),
                  rpm("c2", version="1-1.el9", source="kernel-5.14.0-428.el9.src.rpm"),
                  rpm("d1", arch="", epoch=None), rpm("d2", arch="", epoch=None),
                  rpm("e1", arch="", epoch=3)]
        _, plan = vuln_fold.fold_sbom(sbom(family))
        members = sorted(sorted(m[0] for m in g["members"]) for g in plan["groups"])
        # the labels, the release and the rpm-metadata flag each split the same source; e1 stays alone
        self.assertEqual(members, [["a1", "a2"], ["b1", "b2"], ["c1", "c2"], ["d1", "d2"]])

    def test_different_epoch_alone_does_not_split(self):
        _, plan = vuln_fold.fold_sbom(sbom([rpm("p1", epoch=1), rpm("p2", epoch=2), rpm("p3")]))
        self.assertEqual(len(plan["groups"]), 1)
        self.assertEqual(len(plan["groups"][0]["members"]), 3)

    def test_group_of_one_is_not_folded(self):
        doc = sbom([rpm("kernel-core")])
        _, plan = vuln_fold.fold_sbom(doc)
        self.assertEqual(plan, {"groups": []})
        self.assertEqual(len(doc["artifacts"]), 1)
        self.assertEqual(doc["artifacts"][0]["metadata"]["sourceRpm"], KERNEL_SRC)

    def test_malformed_source_rpm_is_not_a_candidate(self):
        bad = ["", "kernel", "kernel-5.14.0.src.rpm", "kernel-5.14.0-427.el9.src", None, 7]
        doc = sbom([rpm("p%d" % i, source=s) for i, s in enumerate(bad)])
        _, plan = vuln_fold.fold_sbom(doc)
        self.assertEqual(plan, {"groups": []})

    def test_archive_metadata_type_and_legacy_names(self):
        doc = sbom([rpm("a", metadata_type="rpm-archive"), rpm("b", metadata_type="RpmdbMetadata"),
                    rpm("c", metadata_type="rpm-db-entry")])
        _, plan = vuln_fold.fold_sbom(doc)
        self.assertEqual(len(plan["groups"][0]["members"]), 3)

    def test_unrelated_metadata_type_is_not_a_candidate(self):
        doc = sbom([rpm("a", metadata_type="java-archive"), rpm("b", metadata_type="java-archive")])
        _, plan = vuln_fold.fold_sbom(doc)
        self.assertEqual(plan, {"groups": []})


class FoldDebTests(unittest.TestCase):
    def test_linux_aws_family_folds(self):
        doc = sbom([deb("linux-image-6.8.0-1009-aws"), deb("linux-modules-6.8.0-1009-aws"),
                    deb("linux-tools-6.8.0-1009-aws"), deb("bash", source="bash")], distro="ubuntu")
        _, plan = vuln_fold.fold_sbom(doc)
        self.assertEqual(len(plan["groups"]), 1)
        group = plan["groups"][0]
        self.assertEqual(group["type"], "deb")
        self.assertEqual(len(group["members"]), 3)
        for name in ("linux-image-6.8.0-1009-aws", "linux-modules-6.8.0-1009-aws", "linux-tools-6.8.0-1009-aws"):
            meta = by_name(doc, name)[0]["metadata"]
            self.assertEqual((meta["source"], meta["sourceVersion"]), ("", ""))
        synthetic = by_name(doc, group["name"])[0]
        self.assertEqual(synthetic["metadata"]["source"], "linux-aws")
        self.assertEqual(synthetic["purl"], "")
        self.assertEqual(synthetic["cpes"], [])
        self.assertEqual(by_name(doc, "bash")[0]["metadata"]["source"], "bash")

    def test_empty_source_version_uses_the_binary_version(self):
        doc = sbom([deb("linux-image-a", version="1.0"), deb("linux-image-b", version="2.0")], distro="ubuntu")
        _, plan = vuln_fold.fold_sbom(doc)
        self.assertEqual(plan, {"groups": []})
        doc = sbom([deb("linux-image-a", version="1.0"), deb("linux-image-b", version="1.0")], distro="ubuntu")
        _, plan = vuln_fold.fold_sbom(doc)
        self.assertEqual(len(plan["groups"]), 1)

    def test_source_version_groups_different_binary_versions(self):
        doc = sbom([deb("a", version="1.0+b1", source_version="1.0"), deb("b", version="1.0+b2", source_version="1.0")],
                   distro="debian")
        _, plan = vuln_fold.fold_sbom(doc)
        self.assertEqual(len(plan["groups"]), 1)

    def test_default_ignore_rule_packages_are_untouched(self):
        names = ["linux-libc-dev", "linux-headers-6.8.0-1009-aws", "linux-aws-headers-6.8.0-1009",
                 "linux-kbuild-6.8", "linux-headers-aws"]
        doc = sbom([deb(n) for n in names] + [deb("linux-image-x"), deb("linux-modules-x")], distro="ubuntu")
        _, plan = vuln_fold.fold_sbom(doc)
        self.assertEqual(len(plan["groups"]), 1)
        self.assertEqual([m[0] for m in plan["groups"][0]["members"]], ["linux-image-x", "linux-modules-x"])
        for name in names:
            self.assertEqual(by_name(doc, name)[0]["metadata"]["source"], "linux-aws")

    def test_source_equal_to_own_name_is_a_normal_candidate(self):
        doc = sbom([deb("openssl", version="3.0", source="openssl"), deb("libssl3", version="3.0", source="openssl")],
                   distro="debian")
        _, plan = vuln_fold.fold_sbom(doc)
        self.assertEqual(len(plan["groups"]), 1)
        self.assertEqual(sorted(m[0] for m in plan["groups"][0]["members"]), ["libssl3", "openssl"])

    def test_dpkg_archive_entry_type(self):
        doc = sbom([deb("a", metadata_type="dpkg-archive-entry"), deb("b", metadata_type="dpkg-archive-entry")])
        _, plan = vuln_fold.fold_sbom(doc)
        self.assertEqual(len(plan["groups"]), 1)

    def test_rpm_and_deb_never_share_a_group(self):
        doc = sbom([rpm("a", source="linux-1-1.src.rpm"), deb("b", source="linux", source_version="1-1")])
        _, plan = vuln_fold.fold_sbom(doc)
        self.assertEqual(plan, {"groups": []})


class FoldGuardTests(unittest.TestCase):
    def test_almalinux_and_missing_distro_are_not_folded(self):
        for distro in ("almalinux", "AlmaLinux", None, ""):
            doc = sbom(kernel_family(), distro=distro)
            before = copy.deepcopy(doc)
            out, plan = vuln_fold.fold_sbom(doc)
            self.assertEqual(plan, {"groups": []}, distro)
            self.assertEqual(out, before, distro)
        doc = sbom(kernel_family())
        doc["distro"] = None
        _, plan = vuln_fold.fold_sbom(doc)
        self.assertEqual(plan, {"groups": []})

    def test_distro_id_is_case_insensitive_for_other_distros(self):
        _, plan = vuln_fold.fold_sbom(sbom(kernel_family(), distro="RHEL"))
        self.assertEqual(len(plan["groups"]), 1)

    def test_no_artifacts_list(self):
        for doc in ({"distro": {"id": "rhel"}}, {"artifacts": None, "distro": {"id": "rhel"}}, [], None, "x", 5):
            out, plan = vuln_fold.fold_sbom(doc)
            self.assertIs(out, doc)
            self.assertEqual(plan, {"groups": []})

    def test_malformed_artifacts_are_skipped_and_never_raise(self):
        junk = [None, 7, "x", {}, {"type": "rpm"}, {"type": "rpm", "name": "a", "version": "1", "metadata": 5},
                {"type": "rpm", "name": "b", "version": "1", "metadataType": "rpm-db-entry", "metadata": None},
                {"type": "deb", "name": 3, "version": "1"}, {"type": "deb", "name": "c", "version": None,
                 "metadataType": "dpkg-db-entry", "metadata": {"source": "s"}}]
        doc = sbom(junk + kernel_family())
        _, plan = vuln_fold.fold_sbom(doc)
        self.assertEqual(len(plan["groups"]), 1)
        self.assertEqual(len(plan["groups"][0]["members"]), 4)

    def test_plan_is_json_serialisable(self):
        _, plan = vuln_fold.fold_sbom(sbom(kernel_family()))
        self.assertEqual(json.loads(json.dumps(plan)), plan)

    def test_synthetic_names_and_ids_never_collide(self):
        clash = rpm("cloudbolt-fold-1", source="other-1-1.src.rpm")
        clash["id"] = "cloudbolt-fold-2-id"  # the id the second synthetic package would get
        first_two = [rpm("x1", source="s1-1-1.src.rpm"), rpm("x2", source="s1-1-1.src.rpm")]
        second_two = [rpm("y1", source="s2-1-1.src.rpm"), rpm("y2", source="s2-1-1.src.rpm")]
        doc = sbom([clash] + first_two + second_two)
        _, plan = vuln_fold.fold_sbom(doc)
        names = [g["name"] for g in plan["groups"]]
        self.assertEqual(len(names), 2)
        self.assertEqual(len(set(names)), 2)
        self.assertNotIn("cloudbolt-fold-1", names)  # a real package has that name
        ids = [a["id"] for a in doc["artifacts"]]
        self.assertEqual(len(ids), len(set(ids)))
        real_names = {a["name"] for a in doc["artifacts"][:5]}
        self.assertFalse(real_names & set(names))


class UnfoldTests(unittest.TestCase):
    PLAN = {"groups": [{"name": "cloudbolt-fold-1", "type": "rpm",
                        "members": [["kernel-core", "5.14.0-427.el9"], ["kernel-tools", "5.14.0-427.el9"]]}]}

    def test_empty_plan_returns_the_input(self):
        matches = [match("a", "1", "CVE-1")]
        self.assertIs(vuln_fold.unfold(matches, {"groups": []}), matches)
        self.assertIs(vuln_fold.unfold(matches, None), matches)
        self.assertIs(vuln_fold.unfold(matches, {}), matches)

    def test_copies_to_each_member_and_drops_the_synthetic(self):
        fake = match("cloudbolt-fold-1", "5.14.0-427.el9", "CVE-1", cves=[("CVE-1", True)], kev=True, fix="9")
        other = match("bash", "5.1", "CVE-2")
        out = vuln_fold.unfold([other, fake], self.PLAN)
        self.assertEqual([m["pkg_name"] for m in out], ["bash", "kernel-core", "kernel-tools"])
        self.assertIs(out[0], other)
        for copy_ in out[1:]:
            expected = dict(fake, pkg_name=copy_["pkg_name"], pkg_version="5.14.0-427.el9")
            self.assertEqual(copy_, expected)
        self.assertIsNot(out[1]["cves"], out[2]["cves"])
        self.assertIsNot(out[1]["cves"], fake["cves"])
        out[1]["cves"].append({"cve": "CVE-9", "kev": False})
        self.assertEqual(len(out[2]["cves"]), 1)

    def test_merges_with_a_members_own_match(self):
        own = match("kernel-core", "5.14.0-427.el9", "CVE-1", severity="Low", cves=[("CVE-1", False)])
        fake = match("cloudbolt-fold-1", "5.14.0-427.el9", "CVE-1", severity="Critical", kev=True, fix="9",
                     cves=[("CVE-1", True)])
        out = vuln_fold.unfold([own, fake], self.PLAN)
        self.assertEqual([(m["pkg_name"], m["vuln_id"]) for m in out],
                         [("kernel-core", "CVE-1"), ("kernel-tools", "CVE-1")])
        merged = out[0]
        self.assertIs(merged, own)
        self.assertEqual((merged["severity"], merged["sev_rank"]), ("Critical", 4))
        self.assertTrue(merged["kev"])
        self.assertEqual(merged["fix_version"], "9")
        self.assertEqual(merged["cves"], [{"cve": "CVE-1", "kev": True}])

    def test_the_stronger_fix_state_wins_like_grypes_own_merge(self):
        # Seen live on Ubuntu: bind9-libs's own record said not-fixed, its source bind9's said fixed; Grype's merge
        # of the two (mergeFixState) reports fixed, so the unfolded match must too, in either order.
        for order in ((0, 1), (1, 0)):
            own = match("kernel-core", "5.14.0-427.el9", "CVE-1", fix="9")
            own["fix_state"] = "not-fixed"
            fake = match("cloudbolt-fold-1", "5.14.0-427.el9", "CVE-1", fix="9")
            fake["fix_state"] = "fixed"
            pair = [own, fake]
            out = vuln_fold.unfold([pair[order[0]], pair[order[1]]], self.PLAN)
            self.assertEqual({m["pkg_name"]: m["fix_state"] for m in out}, {"kernel-core": "fixed", "kernel-tools": "fixed"})
        own = match("kernel-core", "5.14.0-427.el9", "CVE-1")
        own["fix_state"] = "wont-fix"
        fake = match("cloudbolt-fold-1", "5.14.0-427.el9", "CVE-1")  # unknown
        self.assertEqual(vuln_fold.unfold([own, fake], self.PLAN)[0]["fix_state"], "wont-fix")
        own = match("kernel-core", "5.14.0-427.el9", "CVE-1")
        own["fix_state"] = "fixed"
        fake = match("cloudbolt-fold-1", "5.14.0-427.el9", "CVE-1")
        fake["fix_state"] = "not-fixed"
        self.assertEqual(vuln_fold.unfold([own, fake], self.PLAN)[0]["fix_state"], "fixed")

    def test_own_match_with_higher_severity_is_kept(self):
        own = match("kernel-core", "5.14.0-427.el9", "CVE-1", severity="Critical")
        fake = match("cloudbolt-fold-1", "5.14.0-427.el9", "CVE-1", severity="Low")
        out = vuln_fold.unfold([fake, own], self.PLAN)
        self.assertEqual({m["pkg_name"]: m["severity"] for m in out}, {"kernel-core": "Critical", "kernel-tools": "Low"})

    def test_same_name_other_type_or_version_passes_through(self):
        keep = [match("cloudbolt-fold-1", "1", "CVE-1", pkg_type="deb"), match("kernel-core", "other", "CVE-1")]
        out = vuln_fold.unfold(list(keep), self.PLAN)
        self.assertEqual(out, keep)


class RoundTripTests(unittest.TestCase):
    def test_fold_simulated_grype_unfold(self):
        doc = sbom(kernel_family() + [rpm("bash", version="5.1", source="bash-5.1-1.src.rpm")])
        _, plan = vuln_fold.fold_sbom(doc)
        fake_name = plan["groups"][0]["name"]
        version = "5.14.0-427.el9"
        # what Grype would report: the upstream search once for the synthetic package, one direct match
        # for kernel-tools, one for an untouched package
        grype = [
            match(fake_name, version, "RHSA-1", severity="High", cves=[("CVE-2024-1", False)], fix="5.14.0-500"),
            match(fake_name, version, "RHSA-2", severity="Critical", kev=True, cves=[("CVE-2024-2", True)]),
            match("kernel-tools", version, "RHSA-1", severity="Medium", cves=[("CVE-2024-1", False)]),
            match("bash", "5.1", "RHSA-3", severity="Low"),
        ]
        out = vuln_fold.unfold(grype, plan)
        got = {(m["pkg_name"], m["vuln_id"]): m for m in out}
        members = ["kernel-core", "kernel-modules", "kernel-modules-core", "kernel-tools"]
        self.assertEqual(len(out), 4 * 2 + 1)
        self.assertEqual(set(got), {(n, v) for n in members for v in ("RHSA-1", "RHSA-2")} | {("bash", "RHSA-3")})
        self.assertFalse([m for m in out if m["pkg_name"] == fake_name])
        for name in members:
            self.assertEqual(got[(name, "RHSA-1")]["severity"], "High")  # the merge keeps the higher one
            self.assertEqual(got[(name, "RHSA-1")]["fix_version"], "5.14.0-500")
            self.assertEqual(got[(name, "RHSA-2")]["severity"], "Critical")
            self.assertTrue(got[(name, "RHSA-2")]["kev"])
            self.assertEqual(got[(name, "RHSA-2")]["pkg_version"], version)
        self.assertEqual(got[("bash", "RHSA-3")], match("bash", "5.1", "RHSA-3", severity="Low"))
        # the same findings as an unfolded run would give
        expected = []
        for name in members:
            expected.append(match(name, version, "RHSA-1", severity="High", cves=[("CVE-2024-1", False)],
                                  fix="5.14.0-500"))
            expected.append(match(name, version, "RHSA-2", severity="Critical", kev=True, cves=[("CVE-2024-2", True)]))
        expected.append(match("bash", "5.1", "RHSA-3", severity="Low"))
        key = lambda m: (m["pkg_name"], m["vuln_id"])
        self.assertEqual(sorted(out, key=key), sorted(expected, key=key))


if __name__ == "__main__":
    unittest.main()
