"""
Vulnerabilities XUI: match each source package once.

Pure standard library, like vuln_match. A distro's vulnerability data is keyed
mostly by SOURCE package, so every binary package built from one source (the
kernel-core, kernel-modules and kernel-tools rpms of one kernel source rpm, the
linux-image and linux-modules debs of one linux-aws source) gets the same
thousands of matches from Grype's upstream pass, and Grype keeps each copy in
memory. fold_sbom rewrites the software list so Grype does that upstream search
once per source package, and unfold copies the result to every binary package
afterwards, on the compact rows. The stored findings are the same as without
folding.

What Grype does (v0.122.1, https://github.com/anchore/grype/tree/v0.122.1):
- A syft-json input gets its upstream packages only from the typed metadata,
  not from purl qualifiers (grype/pkg/syft_sbom_provider.go 36-39,
  grype/pkg/package.go 332-362).
- deb (dpkgDataFromPkg, grype/pkg/package.go 440-460): a metadata source that
  is not empty makes the upstream {name: source, version: sourceVersion}; an
  empty sourceVersion means the binary's own version is used
  (grype/pkg/upstream_package.go 16-57). There is no same-name skip for deb.
- rpm (rpmDataFromPkg 463-490, handleSourceRPM 493-510): the metadata sourceRpm
  is parsed with
  ^(?P<name>.*)-(?P<version>.*)-(?P<release>.*)\\.(?P<arch>[a-zA-Z][^.]+)(\\.rpm)$
  and the upstream is {name, version-release}; it is skipped when the parse
  fails or the name equals the package's own name. The upstream has no epoch.
- An upstream package is a copy of the binary package with the name and, when
  not empty, the version replaced (upstream_package.go 16-57). For rpm it gets
  the arch "src" when the package has rpm metadata, which exists only when the
  epoch, the modularity label or the architecture is not empty
  (package.go 352-354 and 463-490, setSrcArchOnUpstream 59-69). The modularity
  label is compared by prefix (qualifier/rpmmodularity).
- The rpm matcher (grype/matcher/rpm/matcher.go 67-119) runs a direct pass by
  the package's own name and one upstream pass per upstream; the dpkg matcher
  (grype/matcher/dpkg/matcher.go 360-413) runs the upstream pass then the
  direct pass. The epoch is not used on the upstream pass (rpm/matcher.go
  223-228; addEpochIfApplicable runs on the direct pass only, line 165), so it
  is not part of the group key. AlmaLinux takes another code path
  (matchAlmaLinux), so it is never folded.
- The CPE search runs for the binary package only, never for an upstream
  (rpm/matcher.go 82-116, dpkg/matcher.go 392-410, matcher/internal/cpe.go
  39-66), and the EOL CPE option is off by default (options/match.go 101-115),
  so the synthetic package carries no CPEs and the members keep theirs.
- The default ignore rules (cmd/grype/cli/commands/root.go 96-118, anchored
  regular expressions in grype/match/ignore.go 292-317 and 344-386) drop the
  indirect matches of rpm kernel-headers (upstream kernel), deb
  linux(-.*)?-headers-.*, linux-libc-dev and linux-kbuild-.* (upstream linux.*).
  Such packages are never folded, so Grype still ignores their kernel matches.
- Nothing else reads sourceRpm, source, sourceVersion or the upstreams, apart
  from the AlmaLinux path, the upstream-name ignore condition and the report's
  artifact.upstreams, which the compact report does not carry (the overlap
  removal in grype/pkg/package.go 230-279 does not read them).

The syft-json shape is that of Syft v1.57.2 (https://github.com/anchore/syft/tree/v1.57.2):
an artifact has id, name, version, type, purl, cpes, locations and metadataType +
metadata. rpm metadata (syft/pkg/rpm.go 37-58, json tags): epoch (null when
unset), architecture, sourceRpm, modularityLabel; metadataType rpm-db-entry or
rpm-archive (internal/packagemetadata/names.go 119-120). deb metadata
(syft/pkg/dpkg.go 30-39): source, sourceVersion, architecture; metadataType
dpkg-db-entry or dpkg-archive-entry (names.go 82-83). The legacy spellings
RpmMetadata, RpmdbMetadata and DpkgMetadata are accepted too, as Syft does.

The plan is {"groups": [{"name", "type", "members": [[name, version], ...]}]}.
"""
import copy
import re

from . import vuln_match

# Grype's own pattern, https://github.com/anchore/grype/blob/v0.122.1/grype/pkg/package.go (handleSourceRPM)
_SOURCE_RPM = re.compile(r"^(?P<name>.*)-(?P<version>.*)-(?P<release>.*)\.(?P<arch>[a-zA-Z][^.]+)(\.rpm)$")
_RPM_TYPES = ("rpm-db-entry", "rpm-archive", "RpmMetadata", "RpmdbMetadata")
_DEB_TYPES = ("dpkg-db-entry", "dpkg-archive-entry", "DpkgMetadata")
# Grype's default ignore rules, as regular expressions; searching anywhere in the
# name excludes at least what Grype's anchored rules exclude, which is safe.
_DEB_NO_FOLD = (
    re.compile(r"linux(-.*)?-headers-.*"),
    re.compile(r"^linux-libc-dev$"),
    re.compile(r"linux-kbuild-.*"),
)
_RPM_NO_FOLD = ("kernel-headers",)
PREFIX = "cloudbolt-fold-"


def _empty_plan():
    return {"groups": []}


def _text(value):
    return value.strip() if isinstance(value, str) else ""


def _metadata(artifact, types):
    meta = artifact.get("metadata")
    if isinstance(meta, dict) and artifact.get("metadataType") in types:
        return meta
    return None


def _rpm_key(artifact, name):
    """Group key of an rpm that Grype searches by an upstream, or None."""
    meta = _metadata(artifact, _RPM_TYPES)
    if meta is None or name in _RPM_NO_FOLD:
        return None
    source = meta.get("sourceRpm")
    parsed = _SOURCE_RPM.match(source) if isinstance(source, str) else None
    if parsed is None or parsed.group("name") == name:
        return None
    label = meta.get("modularityLabel")
    label = label if isinstance(label, str) else ""
    arch = meta.get("architecture")
    has_meta = meta.get("epoch") is not None or bool(label) or (isinstance(arch, str) and bool(arch))
    version = "{}-{}".format(parsed.group("version"), parsed.group("release"))
    return ("rpm", parsed.group("name"), version, label, has_meta)


def _deb_key(artifact, name):
    meta = _metadata(artifact, _DEB_TYPES)
    if meta is None or any(rule.search(name) for rule in _DEB_NO_FOLD):
        return None
    source = meta.get("source")
    if not isinstance(source, str) or not source:
        return None
    source_version = meta.get("sourceVersion")
    if not isinstance(source_version, str) or not source_version:
        source_version = artifact.get("version")
    if not isinstance(source_version, str):
        return None
    return ("deb", source, source_version)


def _candidate_key(artifact):
    if not isinstance(artifact, dict):
        return None
    name, version = artifact.get("name"), artifact.get("version")
    if not isinstance(name, str) or not name or not isinstance(version, str):
        return None
    pkg_type = artifact.get("type")
    if pkg_type == "rpm":
        return _rpm_key(artifact, name)
    if pkg_type == "deb":
        return _deb_key(artifact, name)
    return None


def _plan_groups(artifacts):
    """[(key, [artifact, ...])] of the groups with two or more members, in first-seen order."""
    groups = {}
    for artifact in artifacts:
        key = _candidate_key(artifact)
        if key is not None:
            groups.setdefault(key, []).append(artifact)
    return [(key, members) for key, members in groups.items() if len(members) >= 2]


def _synthetic(first, number, taken_ids):
    name = "{}{}".format(PREFIX, number)
    fake = copy.deepcopy(first)
    # Only uniqueness matters here (no hash: sha1 is refused on FIPS appliances).
    ident = "{}{}-id".format(PREFIX, number)
    while ident in taken_ids:
        ident += "x"
    taken_ids.add(ident)
    fake["id"], fake["name"], fake["purl"], fake["cpes"] = ident, name, "", []
    return fake


def fold_sbom(doc):
    """Fold the packages of one source package into one synthetic package, in
    place. Returns (doc, plan); plan["groups"] is empty when nothing was folded.
    Never raises: a document it cannot read is returned unchanged."""
    try:
        return doc, _fold(doc)
    except Exception:  # folding is an optimisation, it must never fail a scan
        return doc, _empty_plan()


def _fold(doc):
    if not isinstance(doc, dict) or not isinstance(doc.get("artifacts"), list):
        return _empty_plan()
    distro = doc.get("distro")
    distro_id = distro.get("id") if isinstance(distro, dict) else None
    if not isinstance(distro_id, str) or not distro_id.strip() or distro_id.strip().lower() == "almalinux":
        return _empty_plan()
    artifacts = doc["artifacts"]
    groups = _plan_groups(artifacts)
    if not groups:
        return _empty_plan()

    names = {a.get("name") for a in artifacts if isinstance(a, dict)}
    taken_ids = {a.get("id") for a in artifacts if isinstance(a, dict)}
    plan = _empty_plan()
    fakes, blank = [], []
    number = 0
    for key, members in groups:
        number += 1
        while "{}{}".format(PREFIX, number) in names:
            number += 1
        fake = _synthetic(members[0], number, taken_ids)
        names.add(fake["name"])
        fakes.append(fake)
        blank.extend((key[0], member) for member in members)
        seen, listed = set(), []
        for member in members:
            pair = (member["name"], member["version"])
            if pair not in seen:
                seen.add(pair)
                listed.append([pair[0], pair[1]])
        plan["groups"].append({"name": fake["name"], "type": key[0], "members": listed})

    for pkg_type, member in blank:
        meta = member["metadata"]
        if pkg_type == "rpm":
            meta["sourceRpm"] = ""
        else:
            meta["source"] = ""
            meta["sourceVersion"] = ""
    artifacts.extend(fakes)
    return plan


def unfold(matches, plan):
    """Replace the matches of each synthetic package by a copy for every member.

    A copy is merged (vuln_match.merge_matches) into a match the member already
    has with the same (pkg_name, pkg_version, pkg_type, path, vuln_id). Matches of
    packages outside the plan keep their order; new copies are appended at the end."""
    groups = plan.get("groups") if isinstance(plan, dict) else None
    if not groups:
        return matches
    folded = {}
    for group in groups:
        if isinstance(group, dict):
            folded[(group.get("type"), group.get("name"))] = [
                member for member in group.get("members") or [] if isinstance(member, (list, tuple)) and len(member) == 2
            ]
    result, index, fakes = [], {}, []
    for match in matches:
        if (match.get("pkg_type"), match.get("pkg_name")) in folded:
            fakes.append(match)
            continue
        result.append(match)
        index.setdefault(_key(match), match)
    for fake in fakes:
        for name, version in folded[(fake.get("pkg_type"), fake.get("pkg_name"))]:
            clone = copy.deepcopy(fake)
            clone["pkg_name"], clone["pkg_version"] = name, version
            key = _key(clone)
            if key in index:
                existing = index[key]
                state = _stronger_fix_state(existing.get("fix_state"), clone.get("fix_state"))
                vuln_match.merge_matches(existing, clone)
                existing["fix_state"] = state
            else:
                index[key] = clone
                result.append(clone)
    return result


# Without folding, the direct and the upstream match of one package for one vulnerability are one Grype match, and
# Grype merges their fix states by this precedence, whichever record is the base (mergeFixState and
# fixStatePrecedence, grype/match/match.go 144 and 158-172 in v0.122.1). Fix versions and related CVEs are unioned
# there too, which vuln_match.merge_matches already does (highest fix version, CVE union).
_FIX_PRECEDENCE = {"": 0, "unknown": 1, "wont-fix": 2, "not-fixed": 3, "fixed": 4}


def _stronger_fix_state(first, second):
    first, second = first or "", second or ""
    return first if _FIX_PRECEDENCE.get(first, 0) >= _FIX_PRECEDENCE.get(second, 0) else second


def _key(match):
    return (match.get("pkg_name"), match.get("pkg_version"), match.get("pkg_type"), match.get("path"), match.get("vuln_id"))
