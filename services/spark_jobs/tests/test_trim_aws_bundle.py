# SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The AWS SDK bundle is trimmed to the services its roots reach, closed over what they reach in turn.

A service dropped that a kept class names fails only when S3A first reaches it, at a checkpoint write; so the
kept set is derived from the class bytes, and these tests hold the derivation: a service named by a root, by
the bundle's own core, by a kept service, or by its binary name in a resource is kept; one nothing names is
dropped; every kept entry is the bundle's own bytes.
"""
from __future__ import annotations

import importlib.util
import pathlib
import zipfile

import pytest

_spec = importlib.util.spec_from_file_location(
    "trim_aws_bundle", pathlib.Path(__file__).resolve().parents[1] / "trim-aws-bundle.py")
trim_aws_bundle = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(trim_aws_bundle)

SVC = "software/amazon/awssdk/services"


def _jar(path: pathlib.Path, entries: dict[str, bytes]) -> pathlib.Path:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in entries.items():
            z.writestr(name, data)
    return path


def _bundle(tmp_path):
    return _jar(tmp_path / "bundle.jar", {
        "software/amazon/awssdk/core/Client.class": b"\xca\xfe" + f"{SVC}/sso/SsoClient".encode(),
        "META-INF/services/software.amazon.awssdk.Plugin": b"software.amazon.awssdk.services.signin.Plugin\n",
        f"{SVC}/s3/S3Client.class": b"\xca\xfe" + f"{SVC}/sts/StsClient".encode(),
        f"{SVC}/sts/StsClient.class": b"\xca\xfe sts",
        f"{SVC}/sts/": b"",
        f"{SVC}/sso/SsoClient.class": b"\xca\xfe sso",
        f"{SVC}/signin/Plugin.class": b"\xca\xfe signin",
        f"{SVC}/kms/KmsClient.class": b"\xca\xfe kms",
        f"{SVC}/ec2/Ec2Client.class": b"\xca\xfe" + f"{SVC}/iam/IamClient".encode(),
        f"{SVC}/iam/IamClient.class": b"\xca\xfe iam",
    })


def _roots(tmp_path):
    return _jar(tmp_path / "hadoop-aws.jar", {
        "org/apache/hadoop/fs/s3a/S3AFileSystem.class": b"\xca\xfe" + f"{SVC}/s3/S3Client".encode(),
        "org/apache/hadoop/fs/s3a/Kms.class": b"\xca\xfe" + f"{SVC}/kms/KmsClient".encode(),
    })


def _names(path):
    with zipfile.ZipFile(path) as z:
        return {i.filename for i in z.infolist()}


def test_the_reached_services_are_kept_and_the_rest_dropped(tmp_path):
    bundle, roots = _bundle(tmp_path), _roots(tmp_path)
    original = {i.filename: zipfile.ZipFile(bundle).read(i) for i in zipfile.ZipFile(bundle).infolist()}
    kept, total, written = trim_aws_bundle.trim(str(bundle), [str(roots)])
    # s3 and kms from the root, sts from s3, sso from the core, signin by its binary name in a resource.
    assert kept == {"s3", "sts", "kms", "sso", "signin"}
    names = _names(bundle)
    assert not any(n.startswith((f"{SVC}/ec2/", f"{SVC}/iam/")) for n in names)
    assert f"{SVC}/sts/" in names and "META-INF/services/software.amazon.awssdk.Plugin" in names
    assert (total, written) == (len(original), len(names))
    with zipfile.ZipFile(bundle) as z:
        assert all(z.read(n) == original[n] for n in names), "a kept entry is not the bundle's own bytes"


def test_roots_that_reach_no_s3_are_refused(tmp_path):
    bundle = _bundle(tmp_path)
    other = _jar(tmp_path / "other.jar", {"x/Y.class": b"\xca\xfe nothing"})
    before = bundle.read_bytes()
    with pytest.raises(SystemExit, match="s3"):
        trim_aws_bundle.trim(str(bundle), [str(other)])
    assert bundle.read_bytes() == before, "a refused trim rewrote the bundle"
