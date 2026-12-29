"""Coverage gap tests for lionagi/protocols/generic/log.py."""

import csv
import json
import logging
from unittest.mock import patch

import pytest

from lionagi.protocols.generic.log import (
    DataLogger,
    DataLoggerConfig,
    Log,
)

# DataLoggerConfig validators


class TestDataLoggerConfigValidators:
    def test_invalid_extension_raises(self):
        with pytest.raises(ValueError, match="Extension must be"):
            DataLoggerConfig(extension=".xml")

    def test_extension_without_dot_is_normalised(self):
        cfg = DataLoggerConfig(extension="json")
        assert cfg.extension == ".json"

    def test_negative_capacity_raises(self):
        with pytest.raises(ValueError):
            DataLoggerConfig(capacity=-1)

    def test_negative_hash_digits_raises(self):
        with pytest.raises(ValueError):
            DataLoggerConfig(hash_digits=-1)


# Log.from_dict / immutability


class TestLogFromDict:
    def test_from_dict_marks_log_immutable(self):
        original = Log(content={"key": "value"})
        data = original.to_dict(mode="json")
        restored = Log.from_dict(data)
        assert restored.content == {"key": "value"}
        assert restored._immutable is True

    def test_immutable_log_raises_on_mutation(self):
        original = Log(content={"key": "value"})
        data = original.to_dict(mode="json")
        restored = Log.from_dict(data)
        with pytest.raises(AttributeError, match="immutable"):
            restored.content = {"new": "data"}


# Log.create


class TestLogCreate:
    def test_create_from_plain_dict(self):
        log = Log.create({"key": "value", "num": 42})
        assert log.content["key"] == "value"
        assert log.content["num"] == 42

    def test_create_from_non_serializable_returns_error_log(self):
        # to_dict(42, suppress=True) → {} → triggers empty-content path
        log = Log.create(42)
        assert log.content == {"error": "No content to log."}

    def test_create_from_string_returns_error_log(self):
        log = Log.create("not serializable")
        assert log.content == {"error": "No content to log."}


# DataLogger init with dict logs


class TestDataLoggerInitFromDict:
    def test_init_with_the_saved_form_of_lionagi_1x(self):
        first, second = Log(content={"x": 1}), Log(content={"x": 2})
        saved = {
            "id": "7f9c4c1e-0c55-4d1c-9a43-1f3a1c2b5d10",
            "created_at": 1.0,
            "metadata": {"lion_class": "lionagi.protocols.generic.pile.Pile"},
            "collections": [second.to_dict(), first.to_dict()],
            "progression": {"order": [str(first.id), str(second.id)], "name": None},
            "item_type": ["lionagi.protocols.generic.log.Log"],
            "strict_type": True,
        }
        dl = DataLogger(logs=saved, auto_save_on_exit=False)
        assert [log_.content for log_ in dl.logs] == [{"x": 1}, {"x": 2}]

        again = DataLogger(logs=dl.to_dict(), auto_save_on_exit=False)
        assert [log_.id for log_ in again.logs] == [first.id, second.id]

    @pytest.mark.parametrize("times", [0, 2])
    def test_a_saved_order_that_does_not_name_the_saved_logs_is_refused(self, times):
        log_ = Log(content={"x": 1})
        saved = {"collections": [log_.to_dict()], "progression": {"order": [str(log_.id)] * times}}
        with pytest.raises(ValueError, match="does not name the saved Logs"):
            DataLogger(logs=saved, auto_save_on_exit=False)

    @pytest.mark.parametrize("form", ["saved", "list"])
    def test_two_saved_logs_with_one_id_are_refused(self, form):
        log_ = Log(content={"x": 1})
        items = [log_.to_dict(), log_.to_dict()]
        saved = {"collections": items, "progression": {"order": [str(log_.id)]}}
        with pytest.raises(ValueError, match="two saved Logs have one id"):
            DataLogger(logs=saved if form == "saved" else items, auto_save_on_exit=False)


# DataLogger.log — capacity auto-dump failure


class TestDataLoggerLogCapacity:
    def test_capacity_exceeded_dump_failure_logged(self, tmp_path, caplog):
        dl = DataLogger(persist_dir=tmp_path, capacity=1, auto_save_on_exit=False)
        dl.log(Log(content={"a": 1}))

        with patch.object(dl, "dump", side_effect=RuntimeError("disk full")):
            dl.log(Log(content={"b": 2}))

        assert [log.content for log in dl.logs] == [{"a": 1}, {"b": 2}]
        assert caplog.record_tuples == [
            ("lionagi.protocols.generic.log", logging.ERROR, "Failed to auto-dump logs: disk full")
        ]

    def test_kept_entries_are_dumped_again_only_after_capacity_more(self, tmp_path):
        dl = DataLogger(persist_dir=tmp_path, capacity=3, clear_after_dump=False)
        for event in range(10):
            dl.log(Log(content={"event": event}))

        sizes = sorted(len(path.read_text().splitlines()) for path in tmp_path.iterdir())
        assert sizes == [3, 6, 9]
        assert [log.content["event"] for log in dl.logs] == list(range(10))

    def test_a_failing_dump_is_tried_again_only_after_capacity_more(self, tmp_path):
        dl = DataLogger(persist_dir=tmp_path, capacity=3)
        with patch.object(dl, "dump", side_effect=RuntimeError("disk full")) as dump:
            for event in range(8):
                dl.log(Log(content={"event": event}))
        assert dump.call_count == 2
        assert list(tmp_path.iterdir()) == []

        # The disk has room again: the next dump writes every entry that was kept.
        for event in range(8, 10):
            dl.log(Log(content={"event": event}))
        (path,) = tmp_path.iterdir()
        assert len(path.read_text().splitlines()) == 9
        assert [log.content["event"] for log in dl.logs] == [9]

    def test_entries_removed_by_hand_no_longer_delay_the_next_dump(self, tmp_path):
        dl = DataLogger(persist_dir=tmp_path, capacity=3, clear_after_dump=False)
        for event in range(4):
            dl.log(Log(content={"event": event}))
        dl.clear()
        for event in range(4, 8):
            dl.log(Log(content={"event": event}))

        sizes = [len(path.read_text().splitlines()) for path in tmp_path.iterdir()]
        assert sizes == [3, 3]


# DataLogger.dump — various paths


class TestDataLoggerDump:
    def test_dump_with_empty_logs_returns_early(self, tmp_path):
        dl = DataLogger(persist_dir=tmp_path, auto_save_on_exit=False)
        dl.dump()
        assert list(tmp_path.iterdir()) == []

    def test_dump_unsupported_extension_raises(self, tmp_path):
        dl = DataLogger(persist_dir=tmp_path, auto_save_on_exit=False)
        dl.log(Log(content={"x": 1}))
        xml_path = tmp_path / "out.xml"
        with pytest.raises(ValueError, match="Unsupported file extension"):
            dl.dump(persist_path=xml_path)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("way", ["dump", "adump"])
    @pytest.mark.parametrize("clear", [None, True, False])
    async def test_a_log_json_cannot_hold_is_told_and_no_log_is_removed(
        self, tmp_path, caplog, way, clear
    ):
        dl = DataLogger(persist_dir=tmp_path, auto_save_on_exit=False)
        dl.log(Log(content={"x": 1}))
        dl.log(Log(content={"x": object()}))
        before = dl.logs
        json_path = tmp_path / "out.json"

        if way == "dump":
            dl.dump(clear=clear, persist_path=json_path)
        else:
            await dl.adump(clear=clear, persist_path=json_path)

        assert dl.logs == before
        assert not json_path.exists()
        (record,) = caplog.records
        assert record.levelno == logging.WARNING
        assert str(json_path) in record.getMessage()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("way", ["dump", "adump"])
    async def test_a_number_json_does_not_have_is_raised_and_no_log_is_removed(self, tmp_path, way):
        dl = DataLogger(persist_dir=tmp_path, auto_save_on_exit=False)
        dl.log(Log(content={"x": 1}))
        dl.log(Log(content={"x": float("nan")}))
        json_path = tmp_path / "out.json"

        with pytest.raises(ValueError, match="non-finite"):
            if way == "dump":
                dl.dump(persist_path=json_path)
            else:
                await dl.adump(persist_path=json_path)

        assert len(dl.logs) == 2
        assert not json_path.exists()

    def test_dump_non_json_error_re_raises(self, tmp_path):
        import lionagi.protocols.generic.log as log_module

        dl = DataLogger(persist_dir=tmp_path, auto_save_on_exit=False)
        dl.log(Log(content={"x": 1}))
        json_path = tmp_path / "out.json"

        with patch.object(
            log_module,
            "_serialize_records",
            side_effect=RuntimeError("unexpected disk failure"),
        ):
            with pytest.raises(RuntimeError, match="unexpected disk failure"):
                dl.dump(persist_path=json_path)


# What the written files hold


class TimedLog(Log):
    took: float = 0.0


class TestWrittenFiles:
    def test_json_is_a_line_for_each_log_and_reads_back(self, tmp_path):
        dl = DataLogger(auto_save_on_exit=False)
        dl.log(Log(content={"x": "a\nb", "y": "\u732b"}))
        dl.log(Log(content={"x": [1, None]}))
        path = tmp_path / "out.jsonl"
        dl.dump(clear=False, persist_path=path)

        text = path.read_text(encoding="utf-8")
        assert text.count("\n") == 2 and text.endswith("\n")
        assert "\u732b" in text

        read = DataLogger(logs=map(json.loads, text.splitlines()), auto_save_on_exit=False)
        assert [(log.id, log.content) for log in read.logs] == [
            (log.id, log.content) for log in dl.logs
        ]

    def test_the_header_of_a_csv_has_every_key_of_every_log(self, tmp_path):
        dl = DataLogger(auto_save_on_exit=False)
        dl.log(Log(content={"x": 'a, "b"\nc'}))
        dl.log(TimedLog(content={"x": 2}, took=1.5))
        path = tmp_path / "out.csv"
        dl.dump(clear=False, persist_path=path)

        with open(path, encoding="utf-8", newline="") as file:
            rows = list(csv.DictReader(file))
        assert [row["id"] for row in rows] == [str(log.id) for log in dl.logs]
        assert [row["took"] for row in rows] == ["", "1.5"]
        assert rows[0]["content"] == str(dl.logs[0].content)
        assert set(rows[0]) == set(dl.logs[1].to_dict(mode="json"))


# What a dump removes when the logs change while it writes


class TestDumpWhileLogsChange:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("way", ["dump", "adump", "at exit"])
    async def test_only_the_logs_it_wrote_are_removed(self, tmp_path, way):
        import lionagi.protocols.generic.log as log_module

        dl = DataLogger(persist_dir=tmp_path, auto_save_on_exit=False)
        written, replaced = Log(content={"x": 1}), Log(content={"x": 2})
        dl.log(written)
        dl.log(replaced)
        newer = Log.from_dict({**replaced.to_dict(), "content": {"x": "newer"}})
        added = Log(content={"x": 3})
        serialize = log_module._serialize_records

        def serialize_while_logs_change(records, obj_key):
            dl.log(newer)
            dl.log(added)
            return serialize(records, obj_key)

        with patch.object(log_module, "_serialize_records", serialize_while_logs_change):
            if way == "dump":
                dl.dump()
            elif way == "adump":
                await dl.adump()
            else:
                dl.save_at_exit()

        assert newer.id == replaced.id
        assert [log.content for log in dl.logs] == [{"x": "newer"}, {"x": 3}]
        (file,) = tmp_path.iterdir()
        saved = [json.loads(line) for line in file.read_text().splitlines()]
        assert [row["content"] for row in saved] == [{"x": 1}, {"x": 2}]


# DataLogger.adump


class TestDataLoggerAdump:
    @pytest.mark.asyncio
    async def test_adump_writes_json(self, tmp_path):
        dl = DataLogger(persist_dir=tmp_path, auto_save_on_exit=False)
        dl.log(Log(content={"z": 99}))
        json_path = tmp_path / "out.json"
        await dl.adump(persist_path=json_path)
        assert json_path.exists()


# DataLogger._create_path with subfolder


class TestCreatePathSubfolder:
    def test_subfolder_appended_to_path(self, tmp_path):
        dl = DataLogger(
            persist_dir=tmp_path,
            subfolder="mysub",
            use_timestamp=False,
            hash_digits=0,
            auto_save_on_exit=False,
        )
        path = dl._create_path()
        assert "mysub" in str(path)


# DataLogger.save_at_exit


class TestSaveAtExit:
    def test_save_at_exit_with_logs_writes_and_clears(self, tmp_path):
        dl = DataLogger(persist_dir=tmp_path, auto_save_on_exit=False)
        dl.log(Log(content={"exit": "data"}))
        dl.save_at_exit()
        files = list(tmp_path.rglob("*.json"))
        assert len(files) == 1
        assert len(dl.logs) == 0

    def test_save_at_exit_no_logs_does_nothing(self, tmp_path):
        dl = DataLogger(persist_dir=tmp_path, auto_save_on_exit=False)
        dl.save_at_exit()
        assert list(tmp_path.iterdir()) == []

    def test_save_at_exit_json_error_logged_not_raised(self, tmp_path, caplog):
        caplog.set_level(logging.WARNING, logger="lionagi.protocols.generic.log")
        dl = DataLogger(persist_dir=tmp_path, auto_save_on_exit=False)
        dl.log(Log(content={"x": object()}))
        dl.save_at_exit()
        assert len(caplog.records) == 1
        assert caplog.records[0].levelno == logging.WARNING
        assert "1" in caplog.records[0].getMessage()
        assert str(tmp_path) in caplog.records[0].getMessage()
        assert len(dl.logs) == 1

    def test_save_at_exit_other_error_logged_not_raised(self, tmp_path, caplog):
        blocked = tmp_path / "not-a-directory"
        blocked.write_text("file")
        dl = DataLogger(persist_dir=blocked, auto_save_on_exit=False)
        dl.log(Log(content={"x": 1}))
        dl.save_at_exit()
        assert len(caplog.records) == 1
        assert caplog.records[0].levelno == logging.WARNING
        assert "1" in caplog.records[0].getMessage()
        assert str(blocked) in caplog.records[0].getMessage()
        assert [log.content for log in dl.logs] == [{"x": 1}]


# DataLogger.from_config


class TestFromConfig:
    def test_from_config_creates_logger(self):
        cfg = DataLoggerConfig(
            persist_dir="./data/logs",
            auto_save_on_exit=False,
        )
        dl = DataLogger.from_config(cfg)
        assert dl._config is cfg
        assert len(dl.logs) == 0

    def test_from_config_with_initial_logs(self):
        cfg = DataLoggerConfig(auto_save_on_exit=False)
        log = Log(content={"key": "val"})
        dl = DataLogger.from_config(cfg, logs=[log])
        assert len(dl.logs) == 1


# alog async method


class TestDataLoggerAlog:
    @pytest.mark.asyncio
    async def test_alog_adds_log(self):
        dl = DataLogger(auto_save_on_exit=False)
        log = Log(content={"a": 1})
        await dl.alog(log)
        assert len(dl.logs) == 1


# CSV dump path


class TestDataLoggerDumpCSV:
    def test_dump_csv_writes_file(self, tmp_path):
        dl = DataLogger(persist_dir=tmp_path, extension=".csv", auto_save_on_exit=False)
        dl.log(Log(content={"x": 1}))
        dl.dump()
        files = list(tmp_path.glob("*.csv"))
        assert len(files) == 1
