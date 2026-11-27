from pathlib import Path

import pytest
from alembic.config import Config
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError

from alembic import command


def test_existing_slots_survive_upgrade_and_safe_downgrade(tmp_path: Path) -> None:
    cfg = Config()
    cfg.set_main_option("script_location", str(Path(__file__).resolve().parents[1] / "alembic"))
    url = f"sqlite:///{tmp_path / 'migration.db'}"
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "0004")
    engine = create_engine(url)
    with engine.begin() as conn:
        sql = conn.exec_driver_sql
        sql(
            "INSERT INTO mqtt_brokers (id,name,host,port,created_at,updated_at) "
            "VALUES (1,'b','host',123,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"
        )
        sql(
            "INSERT INTO firefly_devices (id,name,mqtt_broker_id,created_at,updated_at) "
            "VALUES (1,'d',1,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"
        )
        sql(
            "INSERT INTO firefly_segments "
            "(id,device_id,channel_num,segment_num_in_channel,first_led_index,last_led_index,"
            "created_at,updated_at) VALUES (1,1,1,1,1,5,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"
        )
        sql(
            "INSERT INTO firefly_slots "
            "(id,device_id,segment_id,slot_index,external_slot_id,segment_position,num_leds,"
            "created_at,updated_at) VALUES (7,1,1,1,'X',1,1,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"
        )
    command.upgrade(cfg, "0005")
    insert = (
        "INSERT INTO firefly_slots (device_id,segment_id,layout,slot_index,external_slot_id,"
        "segment_position,num_leds,created_at,updated_at) "
        "VALUES (1,1,?,?,?,1,1,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"
    )
    with engine.begin() as conn:
        assert conn.exec_driver_sql("SELECT id,layout FROM firefly_slots").one() == (7, "main")
        conn.exec_driver_sql(insert, ("alt", 1, "X"))
        for values in (("bad", 2, "Y"), ("alt", 1, "Y"), ("main", 2, "X")):
            with pytest.raises(IntegrityError):
                conn.exec_driver_sql(insert, values)
    with pytest.raises(RuntimeError, match="Remove alt slots"):
        command.downgrade(cfg, "0004")
    with engine.begin() as conn:
        conn.exec_driver_sql("DELETE FROM firefly_slots WHERE layout='alt'")
    command.downgrade(cfg, "0004")
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT id,external_slot_id FROM firefly_slots").one() == (
            7,
            "X",
        )
    engine.dispose()
