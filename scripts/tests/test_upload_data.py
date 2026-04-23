"""Tests for upload_data.py — CLI parsing and upload orchestration.

The upload now just stages Parquet files under ``raw/<table>/`` on the data
bucket; Glue table registration is handled by the Iceberg conversion PySpark
job. These tests lock in the upload contract.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from scripts.upload_data import TABLE_FILES, main, parse_args


class TestParseArgs:
    def test_requires_bucket_and_region(self):
        with pytest.raises(SystemExit):
            parse_args([])

    def test_basic(self):
        ns = parse_args(["--bucket", "b", "--region", "us-east-1"])
        assert ns.bucket == "b"
        assert ns.region == "us-east-1"

    def test_database_still_accepted_for_backward_compat(self):
        ns = parse_args(["--bucket", "b", "--region", "us-east-1",
                         "--database", "ignored"])
        assert ns.database == "ignored"


class TestMain:
    @patch("scripts.upload_data.boto3")
    @patch("scripts.upload_data.os.path.isfile", return_value=True)
    def test_uploads_every_table_under_raw_prefix(self, _isfile, boto3_mod):
        s3 = MagicMock()
        boto3_mod.Session.return_value.client.return_value = s3

        main(["--bucket", "demo-data", "--region", "us-east-1"])

        # one upload per table
        assert s3.upload_file.call_count == len(TABLE_FILES)
        # keys all start with raw/<table>/
        for call_args in s3.upload_file.call_args_list:
            args, _ = call_args
            _local_path, bucket, key = args
            assert bucket == "demo-data"
            assert key.startswith("raw/")

    @patch("scripts.upload_data.boto3")
    @patch("scripts.upload_data.os.path.isfile", return_value=False)
    def test_exits_non_zero_when_files_missing(self, _isfile, boto3_mod):
        boto3_mod.Session.return_value.client.return_value = MagicMock()
        with pytest.raises(SystemExit) as exc:
            main(["--bucket", "b", "--region", "us-east-1"])
        assert exc.value.code == 1
