"""A failed Docker CLI cannot leave an unexamined daemon child or remove a foreign one."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from wsprrypi_qualification import lifecycle as lc
from wsprrypi_qualification.prepared_release_adapters import CanonicalReleaseAdapter

IMAGE = "sha256:" + "a" * 64


def test_rp1_history_and_authority(monkeypatch, tmp_path):
    from wsprrypi_qualification import prepared_release as release

    base = "3cbc438324d62d16bf325ea8a39e2f081a43ba7c"
    contract = {
        "providerRepository": "WsprryPi/RP1-GPCLK-DKMS",
        "providerRepositoryId": 1334244961,
        "providerLifecycle": "rp1-gpclk-provider-lifecycle-v1",
        **{
            "runtime" + k.title(): "rp1-gpclk-runtime-" + k + "-v1"
            for k in ("update", "binding", "readiness")
        },
    }
    ancestor = base
    version = "2.0.0-dev.1"

    def git(path, operation, *args):
        if operation == "merge-base":
            return ancestor
        if args[-1].endswith(".h"):
            return f'#define RP1_GPCLK_MODULE_VERSION "{version}"'
        return contract if isinstance(contract, str) else json.dumps(contract)

    monkeypatch.setattr(release, "git", git)
    check = release.validate_rp1_source
    check(tmp_path, "a" * 40)
    with pytest.raises(lc.LifecycleError):
        check(tmp_path, base)
    ancestor = "b" * 40
    with pytest.raises(lc.LifecycleError):
        check(tmp_path, "a" * 40)
    ancestor = base
    for invalid in ("1.1.2", "2.0.0-rc.01"):
        version = invalid
        with pytest.raises(lc.LifecycleError):
            check(tmp_path, "a" * 40)
    version = "2.0.0"
    valid = contract.copy()
    contract = '{"providerRepositoryId": 1447332749,' + json.dumps(valid)[1:]
    with pytest.raises(lc.LifecycleError, match="duplicate"):
        check(tmp_path, "a" * 40)
    contract = valid
    contract["providerRepositoryId"] = 1447332749
    with pytest.raises(lc.LifecycleError):
        check(tmp_path, "a" * 40)


def test_same_tag_wrong_rp1_commit_is_not_a_prepared_pair():
    from wsprrypi_qualification import prepared_release as release

    selected = {
        "pico": {"source": "b" * 40, "version": "1.0.0"},
        "rp1": {"source": "c" * 40, "version": "2.0.0"},
    }
    request = {"pi_dependencies": selected, "pico_selection": "explicit"}
    packets = {
        "pi": {
            "source": "a" * 40,
            "ci_pico_source": "b" * 40,
            "default_rp1_tag": "v2.0.0",
            "default_rp1_commit": "c" * 40,
        },
        "pico": {**selected["pico"], "default_selector_required": False},
        "rp1": {**selected["rp1"], "consumer_source_commit": "a" * 40},
    }
    release.check_dependencies(request, packets)
    packets["pi"]["default_rp1_commit"] = "d" * 40
    with pytest.raises(lc.LifecycleError):
        release.check_dependencies(request, packets)


class Daemon(CanonicalReleaseAdapter):
    def __init__(self, *, failure: str = "") -> None:
        super().__init__({})
        self.failure = failure
        self.exists = False
        self.owner = ""
        self.calls: list[list[str]] = []

    def command(self, name: str) -> list[str]:
        return [name]

    def run(self, argv: list[str], root: Path, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(argv)
        if argv[1] == "run":
            self.owner = argv[argv.index("--label") + 1].split("=", 1)[1]
            if self.failure:
                self.exists = True
                raise lc.LifecycleError("interrupted canonical build")
            return {"return_code": 0, "stdout": "{}", "stderr": ""}
        if argv[1] == "rm":
            if self.failure != "cleanup":
                self.exists = False
            return {"return_code": 0, "stdout": "", "stderr": ""}
        assert argv[1:4] == ["inspect", "--type", "container"]
        if not self.exists:
            return {"return_code": 1, "stdout": "[]", "stderr": "Error: No such object"}
        labels = {
            "wsprrypi.qualification.owner": "foreign" if self.failure == "foreign" else self.owner
        }
        if self.failure == "unlabelled":
            labels = None
        value = [
            {
                "Id": "b" * 64,
                "Image": IMAGE,
                "Config": {"Labels": labels},
            }
        ]
        return {"return_code": 0, "stdout": json.dumps(value), "stderr": ""}


def test_success_still_verifies_daemon_container_absent(tmp_path: Path) -> None:
    adapter = Daemon()
    adapter.docker(IMAGE, {}, ["python3", "--version"], tmp_path)
    assert any(call[1] == "inspect" for call in adapter.calls)
    assert not any(call[1] == "rm" for call in adapter.calls)


@pytest.mark.parametrize("failure", ["owned", "foreign", "unlabelled", "cleanup"])
def test_interrupted_cli_inspects_ownership_and_verifies_cleanup(
    tmp_path: Path, failure: str
) -> None:
    adapter = Daemon(failure=failure)
    message = {
        "owned": "interrupted canonical",
        "foreign": "foreign ownership",
        "unlabelled": "foreign ownership",
        "cleanup": "cleanup could not verify",
    }[failure]
    with pytest.raises(ValueError, match=message):
        adapter.docker(IMAGE, {}, ["python3", "--version"], tmp_path)
    assert any(call[1] == "inspect" for call in adapter.calls)
    assert any(call[1] == "rm" for call in adapter.calls) is (
        failure not in {"foreign", "unlabelled"}
    )
    assert adapter.exists is (failure != "owned")


@pytest.mark.parametrize(
    ("source", "run", "comparison", "allowed"),
    [
        ("a" * 40, 1, "", True),
        ("a" * 40, 2, "", True),
        ("a" * 40, 3, "", False),
        ("b" * 40, 3, "ahead", True),
        ("b" * 40, 3, "behind", False),
        ("b" * 40, 3, "diverged", False),
    ],
)
def test_default_pico_preflight_refuses_an_untested_bookmark_before_publication(
    tmp_path: Path, source: str, run: int, comparison: str, allowed: bool
) -> None:
    class Index(CanonicalReleaseAdapter):
        def command(self, name: str) -> list[str]:
            return [name]

        def api(self, repository: str, endpoint: str, root: Path, **kwargs: Any) -> Any:
            assert kwargs.get("method", "GET") == "GET"
            if endpoint.startswith("compare/"):
                return {"status": comparison}
            assert endpoint == "releases/tags/ci-devel"
            return {"draft": False, "prerelease": True, "assets": [], "body": "owner index"}

        def run(self, argv: list[str], root: Path, **kwargs: Any) -> dict[str, Any]:
            return {"stdout": json.dumps({"source": source, "run_id": run, "attempt": 1})}

    adapter = Index({})
    packet = {
        "branch": "devel",
        "repository": "WsprryPi/WsprryPico",
        "source": "a" * 40,
        "helper_source": str(tmp_path),
        "owner_plan": {"receipt": {"run_id": 2, "attempt": 1}},
    }
    if allowed:
        adapter.pico_default_preflight(packet, tmp_path)
    else:
        with pytest.raises(ValueError, match="return to preparation"):
            adapter.pico_default_preflight(packet, tmp_path)
