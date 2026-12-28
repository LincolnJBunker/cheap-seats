from __future__ import annotations

from datetime import date, timedelta
from itertools import pairwise
from typing import Any
from uuid import uuid4

import pytest
from pydantic import ValidationError

from flighttracker.config import MigrationSettings, check_database_url, resolve_ssl_root_cert
from flighttracker.db.repositories import Watch
from flighttracker.jobs import coverage_date
from flighttracker.models import TripType, WatchInput

BASE: dict[str, Any] = {
    "origin": "SLC",
    "destination": "NRT",
    "trip_type": TripType.ROUND_TRIP,
    "depart_from": date(2027, 3, 1),
    "depart_to": date(2027, 5, 31),
    "min_nights": 7,
    "max_nights": 14,
}


class TestWatchInput:
    def test_valid_round_trip(self) -> None:
        assert WatchInput(**BASE).max_nights == 14

    @pytest.mark.parametrize(
        "override",
        [
            {"origin": "slc"},
            {"origin": "SLC'; DROP TABLE watches;--"},
            {"destination": "SLC"},
            {"depart_to": date(2027, 2, 1)},
            {"depart_to": date(2028, 6, 1)},
            {"min_nights": None},
            {"min_nights": 10, "max_nights": 5},
            {"max_price_cents": -100},
            {"unexpected_field": 1},
        ],
    )
    def test_rejects_invalid(self, override: dict[str, Any]) -> None:
        with pytest.raises(ValidationError):
            WatchInput(**{**BASE, **override})

    def test_one_way_cannot_have_nights(self) -> None:
        with pytest.raises(ValidationError):
            WatchInput(**{**BASE, "trip_type": TripType.ONE_WAY})


class TestDatabaseUrl:
    def test_local_url_without_tls_is_fine(self) -> None:
        check_database_url("postgresql+psycopg:///flighttracker")
        check_database_url("postgresql+psycopg://localhost/flighttracker")

    def test_remote_url_must_force_tls(self) -> None:
        with pytest.raises(ValueError, match="sslmode"):
            check_database_url("postgresql+psycopg://u:p@ep-x.us-east-2.aws.neon.tech/neondb")
        check_database_url("postgresql+psycopg://u:p@ep-x.aws.neon.tech/neondb?sslmode=verify-full")

    def test_sslrootcert_system_becomes_certifi_bundle(self) -> None:
        import certifi
        from sqlalchemy.engine import make_url

        url = (
            "postgresql+psycopg://u:p@ep-x.aws.neon.tech/db?sslmode=verify-full&sslrootcert=system"
        )
        resolved = make_url(resolve_ssl_root_cert(url))
        assert resolved.query["sslrootcert"] == certifi.where()
        assert resolved.query["sslmode"] == "verify-full"
        assert resolved.password == "p"  # credentials survive the rewrite

    def test_other_urls_are_untouched(self) -> None:
        url = "postgresql+psycopg:///flighttracker"
        assert resolve_ssl_root_cert(url) == url

    def test_rejects_non_postgres(self) -> None:
        with pytest.raises(ValueError):
            check_database_url("mysql://localhost/x")


class TestReturnBy:
    def test_accepted_for_round_trips(self) -> None:
        watch = WatchInput(**{**BASE, "return_by": date(2027, 6, 1)})
        assert watch.return_by == date(2027, 6, 1)

    def test_rejected_for_one_way(self) -> None:
        one_way = {**BASE, "trip_type": TripType.ONE_WAY, "min_nights": None, "max_nights": None}
        with pytest.raises(ValidationError, match="return-by"):
            WatchInput(**one_way, return_by=date(2027, 6, 1))

    def test_rejected_when_no_trip_fits(self) -> None:
        with pytest.raises(ValidationError, match="too soon"):
            WatchInput(**{**BASE, "return_by": date(2027, 3, 7)})  # leave Mar 1, 7 nights min


class TestScheduling:
    def test_coverage_date_stays_inside_window(self) -> None:
        watch = Watch(
            id=1,
            user_id=uuid4(),
            route_id=1,
            origin="SLC",
            destination="NRT",
            trip_type="round_trip",
            cabin="economy",
            depart_from=date(2027, 3, 1),
            depart_to=date(2027, 3, 10),
            min_nights=7,
            max_nights=13,
            max_price_cents=None,
        )
        for offset in range(30):
            today = date(2026, 11, 1).fromordinal(date(2026, 11, 1).toordinal() + offset)
            target = coverage_date(watch, today)
            assert target is not None
            depart, ret = target
            assert date(2027, 3, 1) <= depart <= date(2027, 3, 10)
            assert ret is not None and 7 <= (ret - depart).days <= 13

    def test_three_weeks_of_checks_reach_every_part_of_a_summer(self) -> None:
        """Regression: checks used to move one day at a time, so June and July were never seen."""
        watch = Watch(
            id=1,
            user_id=uuid4(),
            route_id=1,
            origin="SLC",
            destination="ZRH",
            trip_type="round_trip",
            cabin="economy",
            depart_from=date(2027, 5, 5),
            depart_to=date(2027, 8, 31),
            min_nights=7,
            max_nights=14,
            max_price_cents=None,
        )
        pairs = [coverage_date(watch, date(2026, 12, 16) + timedelta(days=i)) for i in range(21)]
        departs = sorted(p[0] for p in pairs if p)
        assert {d.month for d in departs} == {5, 6, 7, 8}
        edges = [watch.depart_from, *departs, watch.depart_to]
        assert max((b - a).days for a, b in pairwise(edges)) <= 7
        assert len({(p[1] - p[0]).days for p in pairs if p and p[1]}) == 8  # every trip length

    def test_return_by_keeps_every_trip_inside_the_break(self) -> None:
        """Spring break: leave Mar 4-7, 7-9 nights, home by Mar 14. Exactly 9 trips fit."""
        watch = Watch(
            id=1,
            user_id=uuid4(),
            route_id=1,
            origin="SLC",
            destination="FCO",
            trip_type="round_trip",
            cabin="economy",
            depart_from=date(2027, 3, 4),
            depart_to=date(2027, 3, 7),
            min_nights=7,
            max_nights=9,
            max_price_cents=None,
            return_by=date(2027, 3, 14),
        )
        seen = set()
        for i in range(30):
            for checks in range(2):
                pair = coverage_date(watch, date(2026, 12, 27) + timedelta(days=i), checks)
                assert pair is not None and pair[1] is not None
                assert date(2027, 3, 4) <= pair[0] <= date(2027, 3, 7)
                assert pair[1] <= date(2027, 3, 14) and 7 <= (pair[1] - pair[0]).days <= 9
                seen.add(pair)
        assert len(seen) == 9  # every fitting trip gets checked
        # Two weeks of one check a day already covers most of them.
        assert (
            len({coverage_date(watch, date(2026, 12, 27) + timedelta(days=i)) for i in range(14)})
            >= 7
        )

    def test_second_check_on_the_same_day_is_a_different_date(self) -> None:
        watch = Watch(
            id=1,
            user_id=uuid4(),
            route_id=1,
            origin="SLC",
            destination="ZRH",
            trip_type="one_way",
            cabin="economy",
            depart_from=date(2027, 5, 5),
            depart_to=date(2027, 8, 31),
            min_nights=None,
            max_nights=None,
            max_price_cents=None,
        )
        today = date(2026, 12, 16)
        assert len({coverage_date(watch, today, checks_today=n) for n in range(5)}) == 5


class TestMigrationSettings:
    def test_reads_dotenv_and_prefers_migration_url(
        self, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for name in ("FT_DATABASE_URL", "FT_MIGRATION_DATABASE_URL"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".env").write_text(
            "FT_DATABASE_URL=postgresql+psycopg:///worker\n"
            "ft_migration_database_url=postgresql+psycopg:///owner\n"  # names are case-insensitive
        )
        assert MigrationSettings().url() == "postgresql+psycopg:///owner"

    def test_falls_back_to_database_url(
        self, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for name in ("FT_DATABASE_URL", "FT_MIGRATION_DATABASE_URL"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".env").write_text(
            "FT_DATABASE_URL=postgresql+psycopg:///worker\nFT_MIGRATION_DATABASE_URL=\n"
        )
        assert MigrationSettings().url() == "postgresql+psycopg:///worker"
