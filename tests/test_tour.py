"""Tests for multi-station touring-screening selection and confirmation."""
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from pathlib import Path
import json
import subprocess
import sys
import threading
import unittest
from tempfile import TemporaryDirectory

from service.application import Application
from service.domain import catalog, tour, workflow
from service.errors import ServiceError
from service.http_api import ApiServer
from service.scenario import load_steps, play
from tests.caption_fixture import CaptionCase, permission, revision

REPO_ROOT = Path(__file__).resolve().parent.parent

CN_WINDOW = {"start": "2027-04-01", "end": "2027-05-01"}
SH_WINDOW = {"start": "2027-04-10", "end": "2027-04-12"}
TP_WINDOW = {"start": "2027-04-18", "end": "2027-04-20"}

LOCAL_TITLES_A = [
    {"locale": "zh-CN", "title": "礁石清晨"},
    {"locale": "zh-TW", "title": "礁石之晨"},
]
STATIONS_A = [
    {"station_id": "SH", "region": "CN", **SH_WINDOW,
     "query": "礁石清晨", "locale": "zh-CN", "fallback_locale": "zh"},
    {"station_id": "TP", "region": "TW", **TP_WINDOW,
     "query": "礁石之晨", "locale": "zh-TW", "fallback_locale": "zh"},
]


class TourCase(CaptionCase):
    def seed_caption(self, asset="tour-a", film="tour-film", language="zh",
                     quality=90, checksum="a" * 64, titles=None, base_revision=0):
        rec = workflow.stage(self.db, revision(
            asset=asset, film=film, language=language, quality=quality,
            checksum=checksum, base_revision=base_revision))
        current = catalog.revision_record(self.db, asset)
        workflow.publish(self.db, {"asset": asset, "revision": rec["revision"],
                                   "expected_active": current.revision if current else None})
        if titles is not None:
            workflow.labels(self.db, {"asset": asset, "titles": titles})
        return rec

    def grant(self, grant_id, asset="tour-a", region="CN", rev=1,
              start="2027-04-01", end="2027-05-01", expected_version=0, **extra):
        return workflow.record_permission(self.db, permission(
            grant_id=grant_id, asset=asset, revision=rev, region=region,
            start=start, end=end, expected_version=expected_version, **extra))

    def create_tour(self, tour_id="T1", stations=None, **overrides):
        data = {"tour_id": tour_id, "subtitle": "zh",
                "stations": STATIONS_A if stations is None else stations}
        data.update(overrides)
        return workflow.create_tour(self.db, data)

    def station(self, tour_id, station_id):
        view = tour.read_tour(self.db, tour_id)
        return next(s for s in view["stations"] if s["station_id"] == station_id)


class TourSelectionTests(TourCase):
    def setUp(self):
        super().setUp()
        self.seed_caption(titles=LOCAL_TITLES_A)
        self.grant("GA-CN", region="CN")
        self.grant("GA-TW", region="TW")

    def test_every_station_must_hit_the_common_revision(self):
        # A second asset is textually reachable only by SH, so it cannot be a
        # common revision for the whole tour.
        self.seed_caption(asset="only-sh", film="other", checksum="b" * 64,
                          titles=[{"locale": "zh-CN", "title": "礁石清晨"}])
        self.grant("OS-CN", asset="only-sh", region="CN")
        self.create_tour()
        view = tour.select_tour(self.db, {"tour_id": "T1"})
        self.assertEqual([c["asset"] for c in view["ranking"]], ["tour-a"])
        self.assertEqual(view["selected"]["asset"], "tour-a")
        self.assertEqual({s["station_id"] for s in view["stations"]}, {"SH", "TP"})

    def test_rank_by_the_worst_station_relevance(self):
        # film-a matches each station's exact local title; film-b only shares
        # the generic bigram, so its worst-station score is far lower.
        self.seed_caption(asset="tour-b", film="other-film", quality=90,
                          checksum="b" * 64,
                          titles=[{"locale": "zh-CN", "title": "礁石"},
                                  {"locale": "zh-TW", "title": "礁石"}])
        self.grant("GB-CN", asset="tour-b", region="CN")
        self.grant("GB-TW", asset="tour-b", region="TW")
        self.create_tour()
        view = tour.select_tour(self.db, {"tour_id": "T1"})
        order = [c["asset"] for c in view["ranking"]]
        self.assertEqual(order, ["tour-a", "tour-b"])
        worst_a = view["ranking"][0]["tour_score"]
        worst_b = view["ranking"][1]["tour_score"]
        self.assertGreater(worst_a, worst_b)
        for candidate in view["ranking"]:
            self.assertEqual(candidate["tour_score"],
                             min(s["score"] for s in candidate["stations"]))

    def test_single_grant_must_cover_each_stations_full_window(self):
        # Adjacent grants cannot be concatenated: one ends the day before the
        # use window ends and the other starts at that boundary.
        self.db.execute("DELETE FROM permission WHERE grant_id='GA-CN'")
        self.grant("GA-CN-1", region="CN", start="2027-04-01", end="2027-04-11")
        self.grant("GA-CN-2", region="CN", start="2027-04-11", end="2027-04-30")
        self.create_tour()
        view = tour.select_tour(self.db, {"tour_id": "T1"})
        self.assertIsNone(view["selected"])
        self.assertEqual(view["status"], "blocked")
        self.assertTrue(any(d["station_id"] == "SH" and d["reason"] ==
                            "no_active_grant_for_window" for d in view["diagnostics"]))
        # One grant spanning the whole window makes the tour selectable.
        self.grant("GA-CN-FULL", region="CN", start="2027-04-01", end="2027-05-01")
        view = tour.select_tour(self.db, {"tour_id": "T1"})
        self.assertEqual(view["selected"]["asset"], "tour-a")
        sh = self.station("T1", "SH")
        self.assertEqual(sh["authorization"]["grant_id"], "GA-CN-FULL")

    def test_region_and_purpose_rights_never_mix(self):
        self.db.execute("DELETE FROM permission WHERE grant_id='GA-CN'")
        self.grant("GA-US", region="US")
        self.create_tour()
        view = tour.select_tour(self.db, {"tour_id": "T1"})
        self.assertIsNone(view["selected"])
        sh_diag = next(d for d in view["diagnostics"] if d["station_id"] == "SH")
        self.assertEqual(sh_diag["reason"], "no_active_grant_for_window")
        sh = self.station("T1", "SH")
        self.assertIsNone(sh["authorization"])

    def test_create_validates_tour_and_stations(self):
        with self.assertRaises(ValueError):
            tour.create_tour(self.db, {"tour_id": "T1", "stations": []})
        with self.assertRaises(ValueError):
            self.create_tour(stations=[dict(STATIONS_A[0], station_id="SH"),
                                       dict(STATIONS_A[0], station_id="SH")])
        with self.assertRaises(ValueError):
            self.create_tour(stations=[dict(STATIONS_A[0], region="CNY")])
        with self.assertRaises(ValueError):
            self.create_tour(stations=[dict(STATIONS_A[0], end="2027-04-09")])
        with self.assertRaises(ValueError):
            tour.read_tour(self.db, "missing")

    def test_tour_level_window_is_inherited_by_stations(self):
        data = {"tour_id": "T-WIN", "subtitle": "zh",
                "start": "2027-04-01", "end": "2027-05-01",
                "stations": [{"station_id": "SH", "region": "CN",
                              "query": "礁石清晨", "locale": "zh-CN"}]}
        tour.create_tour(self.db, data)
        sh = self.station("T-WIN", "SH")
        self.assertEqual(sh["window"], {"start": "2027-04-01", "end": "2027-05-01"})


class TourConfirmationTests(TourCase):
    def setUp(self):
        super().setUp()
        self.seed_caption(titles=LOCAL_TITLES_A)
        self.grant("GA-CN", region="CN")
        self.grant("GA-TW", region="TW")
        self.create_tour()
        tour.select_tour(self.db, {"tour_id": "T1"})

    def test_first_confirmation_locks_and_issues_one_credential(self):
        result = tour.confirm_station(self.db, {"tour_id": "T1", "station_id": "SH"})
        self.assertTrue(result["confirmed"])
        self.assertTrue(result["issued"])
        self.assertFalse(result["duplicate"])
        self.assertEqual(result["receipt"], "tour:T1:SH")
        self.assertEqual(result["asset"], "tour-a")
        self.assertEqual(result["revision"], 1)
        self.assertEqual(result["tour_status"], "locked")
        self.assertEqual(result["locked_station_id"], "SH")
        self.assertEqual(result["authorization"]["grant_id"], "GA-CN")
        row = self.db.execute("SELECT * FROM tour WHERE tour_id='T1'").fetchone()
        self.assertEqual(row["status"], "locked")
        self.assertEqual(row["locked_station_id"], "SH")
        self.assertEqual(self.db.execute("SELECT count(*) c FROM tour_credential").fetchone()["c"], 1)
        self.assertEqual(self.db.execute("SELECT count(*) c FROM clearance").fetchone()["c"], 1)

    def test_confirmation_retry_never_duplicates_credential(self):
        first = tour.confirm_station(self.db, {"tour_id": "T1", "station_id": "SH"})
        second = tour.confirm_station(self.db, {"tour_id": "T1", "station_id": "SH"})
        self.assertFalse(first["duplicate"])
        self.assertTrue(second["duplicate"])
        self.assertEqual(first["receipt"], second["receipt"])
        self.assertEqual(self.db.execute(
            "SELECT count(*) c FROM tour_credential WHERE tour_id='T1' AND station_id='SH'"
        ).fetchone()["c"], 1)
        self.assertEqual(self.db.execute(
            "SELECT count(*) c FROM clearance WHERE receipt='tour:T1:SH'").fetchone()["c"], 1)

    def test_application_idempotency_key_replays_confirmation(self):
        with TemporaryDirectory() as directory:
            app = Application(Path(directory) / "key.sqlite3", workflow.configure,
                              workflow.ACTIONS, workflow.REPLAY_ACTIONS)
            app.dispatch("stage-caption", revision(asset="tour-a", film="tour-film",
                                                   language="zh", checksum="a" * 64))
            app.dispatch("add-titles", {"asset": "tour-a", "titles": LOCAL_TITLES_A})
            app.dispatch("publish-caption", {"asset": "tour-a", "revision": 1})
            app.dispatch("record-permission", permission(grant_id="GA-CN", asset="tour-a",
                                                         region="CN", **CN_WINDOW))
            app.dispatch("create-tour", {"tour_id": "T1", "subtitle": "zh",
                                         "stations": [STATIONS_A[0]]})
            first, replayed_first = app.dispatch(
                "confirm-station", {"tour_id": "T1", "station_id": "SH"}, "confirm-key-1")
            second, replayed_second = app.dispatch(
                "confirm-station", {"tour_id": "T1", "station_id": "SH"}, "confirm-key-1")
            self.assertFalse(replayed_first)
            self.assertTrue(replayed_second)
            self.assertEqual(first["receipt"], second["receipt"])
            with app.storage.connection() as db:
                self.assertEqual(db.execute("SELECT count(*) c FROM tour_credential").fetchone()["c"], 1)

    def test_pre_lock_loss_reselects_the_whole_tour(self):
        # film-a is the best common candidate; revoke its SH grant. The next
        # first-station confirmation must re-run site-wide selection and
        # lock the still-fully-licensed film-b instead.
        self.seed_caption(asset="tour-b", film="other-film", checksum="b" * 64,
                          titles=[{"locale": "zh-CN", "title": "礁石"},
                                  {"locale": "zh-TW", "title": "礁石"}])
        self.grant("GB-CN", asset="tour-b", region="CN")
        self.grant("GB-TW", asset="tour-b", region="TW")
        # A fresh plan ranks film-a first.
        plan = tour.select_tour(self.db, {"tour_id": "T1"})
        self.assertEqual(plan["selected"]["asset"], "tour-a")
        workflow.revoke_permission(self.db, {"grant_id": "GA-CN", "expected_version": 1,
                                            "reference": "lost before confirm"})
        result = tour.confirm_station(self.db, {"tour_id": "T1", "station_id": "SH"})
        self.assertTrue(result["confirmed"], result)
        self.assertEqual(result["asset"], "tour-b")
        self.assertEqual(result["revision"], 1)
        self.assertEqual(result["authorization"]["grant_id"], "GB-CN")
        view = tour.read_tour(self.db, "T1")
        self.assertEqual(view["selected"]["asset"], "tour-b")
        self.assertEqual(view["locked"]["station_id"], "SH")
        # The explicit selection action also performs the same whole-tour reselect.
        self.assertEqual(tour.select_tour(self.db, {"tour_id": "T1"})["status"], "locked")

    def test_pre_lock_loss_without_alternative_blocks_confirmation(self):
        workflow.revoke_permission(self.db, {"grant_id": "GA-CN", "expected_version": 1,
                                            "reference": "only CN grant gone"})
        result = tour.confirm_station(self.db, {"tour_id": "T1", "station_id": "SH"})
        self.assertFalse(result["confirmed"])
        self.assertFalse(result["issued"])
        self.assertEqual(result["reason"], "no_common_selection")
        self.assertNotIn("duplicate", result)
        view = tour.read_tour(self.db, "T1")
        self.assertEqual(view["status"], "blocked")
        self.assertIsNone(view["locked"])
        self.assertEqual(view["confirmed_stations"], [])
        self.assertEqual(self.db.execute("SELECT count(*) c FROM tour_credential").fetchone()["c"], 0)

    def test_post_lock_new_publication_does_not_move_confirmed_revision(self):
        tour.confirm_station(self.db, {"tour_id": "T1", "station_id": "SH"})
        self.seed_caption(quality=99, checksum="c" * 64, base_revision=1)
        # seed_caption stages revision 2 and publishes it over revision 1.
        plan = tour.select_tour(self.db, {"tour_id": "T1"})
        self.assertEqual(plan["status"], "locked")
        self.assertEqual(plan["selected"]["revision"], 1)
        tp = tour.confirm_station(self.db, {"tour_id": "T1", "station_id": "TP"})
        self.assertTrue(tp["confirmed"])
        self.assertEqual(tp["revision"], 1)
        checked = tour.verify_tour_credential(
            self.db, {"receipt": "tour:T1:TP", "on": "2027-04-19"})
        self.assertTrue(checked["valid"])
        self.assertEqual(checked["revision"], 1)
        # The stock single-delivery checkpoint keeps its baseline revision rule.
        stock = workflow.verify_delivery(self.db, {"receipt": "tour:T1:TP", "on": "2027-04-19"})
        self.assertFalse(stock["valid"])
        self.assertEqual(stock["reason"], "revision_changed")

    def test_missing_station_authorization_is_fixed_by_same_revision_supplement(self):
        tour.confirm_station(self.db, {"tour_id": "T1", "station_id": "SH"})
        workflow.revoke_permission(self.db, {"grant_id": "GA-TW", "expected_version": 1,
                                            "reference": "TP basis withdrawn"})
        missing = tour.confirm_station(self.db, {"tour_id": "T1", "station_id": "TP"})
        self.assertFalse(missing["confirmed"])
        self.assertEqual(missing["reason"], "missing_authorization")
        supplement = missing["supplement"]
        self.assertEqual(supplement["action"], "record-permission")
        self.assertEqual((supplement["asset"], supplement["revision"]), ("tour-a", 1))
        self.assertEqual((supplement["region"], supplement["purpose"]), ("TW", "screening"))
        self.assertEqual((supplement["start"], supplement["end"]),
                         (TP_WINDOW["start"], TP_WINDOW["end"]))
        self.assertEqual(self.db.execute("SELECT count(*) c FROM tour_credential").fetchone()["c"], 1)
        # Same revision, new grant evidence: 同版补证.
        self.grant("GA-TW-2", region="TW", rev=1, reference="same revision supplement")
        issued = tour.confirm_station(self.db, {"tour_id": "T1", "station_id": "TP"})
        self.assertTrue(issued["confirmed"])
        self.assertEqual(issued["revision"], 1)
        self.assertEqual(issued["authorization"]["grant_id"], "GA-TW-2")
        retry = tour.confirm_station(self.db, {"tour_id": "T1", "station_id": "TP"})
        self.assertTrue(retry["duplicate"])
        self.assertEqual(self.db.execute("SELECT count(*) c FROM tour_credential").fetchone()["c"], 2)

    def test_issued_credential_keeps_original_basis_and_disables_on_revocation(self):
        tour.confirm_station(self.db, {"tour_id": "T1", "station_id": "SH"})
        issued_quote = dict(self.db.execute(
            "SELECT * FROM clearance WHERE receipt='tour:T1:SH'").fetchone())
        workflow.revoke_permission(self.db, {"grant_id": "GA-CN", "expected_version": 1,
                                            "reference": "withdraw SH basis"})
        # The stored evidence is untouched.
        stored = dict(self.db.execute(
            "SELECT * FROM clearance WHERE receipt='tour:T1:SH'").fetchone())
        self.assertEqual(stored, issued_quote)
        view = tour.read_tour(self.db, "T1")
        sh = next(s for s in view["stations"] if s["station_id"] == "SH")
        self.assertEqual(sh["credential"]["status"], "disabled")
        self.assertEqual(sh["credential"]["reason"], "license_revoked")
        self.assertEqual(sh["credential"]["basis"]["grant_id"], "GA-CN")
        self.assertEqual(sh["credential"]["basis"]["version"], 1)
        checked = tour.verify_tour_credential(
            self.db, {"receipt": "tour:T1:SH", "on": "2027-04-11"})
        self.assertFalse(checked["valid"])
        self.assertEqual(checked["reason"], "license_revoked")

    def test_readback_carries_each_stations_matched_title_and_authorization(self):
        tour.confirm_station(self.db, {"tour_id": "T1", "station_id": "SH"})
        tour.confirm_station(self.db, {"tour_id": "T1", "station_id": "TP"})
        view = tour.read_tour(self.db, "T1")
        by_station = {s["station_id"]: s for s in view["stations"]}
        self.assertEqual(by_station["SH"]["matched"]["title"], "礁石清晨")
        self.assertEqual(by_station["SH"]["matched"]["locale"], "zh-cn")
        self.assertEqual(by_station["SH"]["matched"]["asset"], "tour-a")
        self.assertEqual(by_station["SH"]["matched"]["revision"], 1)
        self.assertIn("礁石", by_station["SH"]["matched"]["matched_terms"])
        # Retrieval-vocabulary aliases.
        self.assertEqual(by_station["SH"]["evidence"]["title"], "礁石清晨")
        self.assertEqual(by_station["SH"]["evidence"]["matched"],
                         by_station["SH"]["matched"]["matched_terms"])
        self.assertEqual(by_station["SH"]["authorization"]["grant_id"], "GA-CN")
        self.assertEqual(by_station["SH"]["permission"]["grant_id"], "GA-CN")
        self.assertEqual(by_station["TP"]["matched"]["title"], "礁石之晨")
        self.assertEqual(by_station["TP"]["authorization"]["grant_id"], "GA-TW")
        self.assertEqual(by_station["TP"]["permission"]["grant_id"], "GA-TW")
        self.assertEqual(view["confirmed_stations"], ["SH", "TP"])
        self.assertEqual(view["issued_count"], 2)

    def test_verify_credential_checks_window_and_unknown_receipt(self):
        tour.confirm_station(self.db, {"tour_id": "T1", "station_id": "SH"})
        self.assertTrue(tour.verify_tour_credential(
            self.db, {"tour_id": "T1", "station_id": "SH", "on": "2027-04-11"})["valid"])
        outside = tour.verify_tour_credential(
            self.db, {"receipt": "tour:T1:SH", "on": "2027-04-12"})
        self.assertFalse(outside["valid"])
        self.assertEqual(outside["reason"], "outside_delivery_window")
        unknown = tour.verify_tour_credential(self.db, {"receipt": "nope"})
        self.assertEqual(unknown["reason"], "unknown_receipt")

    def test_add_station_before_lock_and_rejects_after_lock(self):
        added = workflow.add_tour_station(self.db, {
            "tour_id": "T1", "station_id": "GZ", "region": "CN",
            "start": "2027-04-22", "end": "2027-04-24",
            "query": "礁石清晨", "locale": "zh-CN"})
        self.assertEqual(added["station_count"], 3)
        tour.confirm_station(self.db, {"tour_id": "T1", "station_id": "SH"})
        with self.assertRaises(ValueError):
            workflow.add_tour_station(self.db, {
                "tour_id": "T1", "station_id": "GZ2", "region": "CN",
                "start": "2027-04-22", "end": "2027-04-24",
                "query": "礁石清晨", "locale": "zh-CN"})

    def test_list_tours_reports_counts(self):
        tour.confirm_station(self.db, {"tour_id": "T1", "station_id": "SH"})
        listing = workflow.list_tours(self.db, {})
        self.assertEqual(listing["tours"][0]["tour_id"], "T1")
        self.assertEqual(listing["tours"][0]["stations"], 2)
        self.assertEqual(listing["tours"][0]["credentials"], 1)
        self.assertEqual(listing["tours"][0]["locked_station_id"], "SH")


class TourConcurrencyTests(unittest.TestCase):
    """Revocation and confirmation serialize by commit order."""

    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "race.sqlite3"
        self.app = Application(self.path, workflow.configure, workflow.ACTIONS,
                               workflow.REPLAY_ACTIONS)

    def seed_pair(self, index):
        asset, tour_id, grant_id = f"film-{index}", f"T{index}", f"G-{index}"
        checksum = format(index, "064x")
        self.app.dispatch("stage-caption", revision(
            asset=asset, film=f"film-{index}", language="zh", checksum=checksum))
        self.app.dispatch("add-titles", {"asset": asset, "titles": [
            {"locale": "zh-CN", "title": "礁石清晨"}]})
        self.app.dispatch("publish-caption", {"asset": asset, "revision": 1})
        self.app.dispatch("record-permission", permission(
            grant_id=grant_id, asset=asset, region="CN", **CN_WINDOW))
        self.app.dispatch("create-tour", {"tour_id": tour_id, "subtitle": "zh",
                                          "stations": [{
                                              "station_id": "S1", "region": "CN",
                                              **SH_WINDOW, "query": "礁石清晨",
                                              "locale": "zh-CN"}]})

    def test_revoke_and_confirm_race_has_one_linearizable_outcome(self):
        pairs = 12
        for index in range(pairs):
            self.seed_pair(index)
        barriers = [threading.Barrier(2) for _ in range(pairs)]

        def confirm(index):
            barriers[index].wait()
            try:
                result, _ = self.app.dispatch(
                    "confirm-station", {"tour_id": f"T{index}", "station_id": "S1"})
                return ("ok", result)
            except ServiceError as exc:
                return ("error", exc.status, exc.code)

        def revoke(index):
            barriers[index].wait()
            try:
                result, _ = self.app.dispatch(
                    "revoke-permission",
                    {"grant_id": f"G-{index}", "expected_version": 1, "reference": "race"})
                return ("ok", result)
            except ServiceError as exc:
                return ("error", exc.status, exc.code)

        with ThreadPoolExecutor(max_workers=24) as pool:
            confirms = [pool.submit(confirm, i) for i in range(pairs)]
            revokes = [pool.submit(revoke, i) for i in range(pairs)]
            confirm_outcomes = [future.result() for future in confirms]
            revoke_outcomes = [future.result() for future in revokes]

        for index, (confirm_outcome, revoke_outcome) in enumerate(
                zip(confirm_outcomes, revoke_outcomes)):
            self.assertEqual(revoke_outcome[0], "ok", revoke_outcome)
            self.assertTrue(revoke_outcome[1]["revoked"])
            self.assertEqual(confirm_outcome[0], "ok", confirm_outcome)

        with self.app.storage.connection() as db:
            for index, outcome in enumerate(confirm_outcomes):
                tour_row = db.execute("SELECT status,locked_station_id FROM tour WHERE tour_id=?",
                                      (f"T{index}",)).fetchone()
                credential_count = db.execute(
                    "SELECT count(*) c FROM tour_credential WHERE tour_id=?",
                    (f"T{index}",)).fetchone()["c"]
                clearance_count = db.execute(
                    "SELECT count(*) c FROM clearance WHERE receipt=?",
                    (f"tour:T{index}:S1",)).fetchone()["c"]
                result = outcome[1]
                if result.get("confirmed"):
                    # Confirmation committed first: the credential exists and
                    # keeps its basis; the later revocation disables it.
                    self.assertEqual(tour_row["locked_station_id"], "S1")
                    self.assertEqual(credential_count, 1)
                    self.assertEqual(clearance_count, 1)
                    view = tour.read_tour(db, f"T{index}")
                    cred = view["stations"][0]["credential"]
                    self.assertEqual(cred["status"], "disabled")
                    self.assertEqual(cred["reason"], "license_revoked")
                    checked = tour.verify_tour_credential(
                        db, {"receipt": f"tour:T{index}:S1", "on": "2027-04-11"})
                    self.assertFalse(checked["valid"])
                    self.assertEqual(checked["reason"], "license_revoked")
                else:
                    # Revocation committed first: whole-tour reselect found no
                    # alternative and no credential or lock was produced.
                    self.assertEqual(result["reason"], "no_common_selection")
                    self.assertIsNone(tour_row["locked_station_id"])
                    self.assertEqual(credential_count, 0)
                    self.assertEqual(clearance_count, 0)


class TourHttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = TemporaryDirectory()
        cls.addClassCleanup(cls.directory.cleanup)
        cls.app = Application(Path(cls.directory.name) / "http-tour.sqlite3",
                              workflow.configure, workflow.ACTIONS, workflow.REPLAY_ACTIONS)
        cls.server = ApiServer(("127.0.0.1", 0), cls.app)
        cls.addClassCleanup(cls.server.server_close)
        worker = threading.Thread(target=cls.server.serve_forever,
                                  kwargs={"poll_interval": 0.02}, daemon=True)
        worker.start()
        cls.addClassCleanup(worker.join, 2)
        cls.addClassCleanup(cls.server.shutdown)
        cls.app.dispatch("stage-caption", revision(asset="tour-a", film="tour-film",
                                                  language="zh", checksum="a" * 64))
        cls.app.dispatch("add-titles", {"asset": "tour-a", "titles": LOCAL_TITLES_A})
        cls.app.dispatch("publish-caption", {"asset": "tour-a", "revision": 1})
        cls.app.dispatch("record-permission", permission(grant_id="GA-CN", asset="tour-a",
                                                        region="CN", **CN_WINDOW))
        cls.app.dispatch("record-permission", permission(grant_id="GA-TW", asset="tour-a",
                                                        region="TW", **CN_WINDOW))

    def request(self, action, body, headers=None):
        conn = HTTPConnection(*self.server.server_address, timeout=5)
        self.addCleanup(conn.close)
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        conn.request("POST", f"/v1/actions/{action}", raw,
                     {"Content-Type": "application/json", **(headers or {})})
        response = conn.getresponse()
        return response.status, json.loads(response.read())

    def test_tour_flow_over_http_with_alias_and_key_replay(self):
        status, listed = self.request_raw_get("/v1/actions")
        self.assertEqual(status, 200)
        self.assertIn("confirm-station", listed["actions"])
        self.assertIn("plan-tour", listed["actions"])

        code, body = self.request("create-tour", {"tour_id": "T1", "subtitle": "zh",
                                                  "stations": STATIONS_A})
        self.assertEqual(code, 200, body)
        self.assertEqual(body["result"]["status"], "draft")
        self.assertEqual(body["result"]["station_count"], 2)

        code, body = self.request("plan-tour", {"tour_id": "T1"})
        self.assertEqual(code, 200, body)
        self.assertEqual(body["result"]["status"], "selected")
        self.assertEqual(body["result"]["selected"]["asset"], "tour-a")

        headers = {"Idempotency-Key": "http-confirm-sh"}
        code, first = self.request("confirm-station",
                                   {"tour_id": "T1", "station_id": "SH"}, headers)
        self.assertEqual(code, 200, first)
        self.assertFalse(first["replayed"])
        self.assertTrue(first["result"]["issued"])
        code, replay = self.request("confirm-station",
                                    {"tour_id": "T1", "station_id": "SH"}, headers)
        self.assertEqual(code, 200, replay)
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["result"]["receipt"], first["result"]["receipt"])

        code, body = self.request("get-tour", {"tour_id": "T1"})
        self.assertEqual(code, 200, body)
        stations = {s["station_id"]: s for s in body["result"]["stations"]}
        self.assertEqual(stations["SH"]["matched"]["title"], "礁石清晨")
        self.assertEqual(stations["TP"]["matched"]["title"], "礁石之晨")
        self.assertEqual(stations["SH"]["authorization"]["grant_id"], "GA-CN")

    def request_raw_get(self, path):
        conn = HTTPConnection(*self.server.server_address, timeout=5)
        self.addCleanup(conn.close)
        conn.request("GET", path)
        response = conn.getresponse()
        return response.status, json.loads(response.read())


class TourScenarioFixtureTests(unittest.TestCase):
    def test_tour_fixture_plays_end_to_end(self):
        with TemporaryDirectory() as directory:
            app = Application(Path(directory) / "tour-scenario.sqlite3",
                              workflow.configure, workflow.ACTIONS)
            steps = load_steps(REPO_ROOT / "fixtures" / "tour.json")
            result = play(app, steps)
            self.assertEqual(result["passed"], len(steps))
            self.assertEqual(len(app.recent_actions(100)), len(steps))
            view = app.dispatch("get-tour", {"tour_id": "T-TOUR-1"})[0]
            self.assertEqual(view["status"], "locked")
            self.assertEqual(view["confirmed_stations"], ["SH", "TP"])
            self.assertEqual(view["issued_count"], 2)
            by_station = {s["station_id"]: s for s in view["stations"]}
            self.assertEqual(by_station["SH"]["matched"]["title"], "礁石清晨")
            self.assertEqual(by_station["SH"]["matched"]["revision"], 2)
            self.assertIsNone(by_station["SH"]["authorization"])
            self.assertEqual(by_station["SH"]["credential"]["status"], "disabled")
            self.assertEqual(by_station["SH"]["credential"]["reason"], "license_revoked")
            self.assertEqual(by_station["SH"]["credential"]["basis"]["grant_id"], "T-CN")
            self.assertEqual(by_station["SH"]["credential"]["basis"]["version"], 3)
            self.assertEqual(by_station["TP"]["matched"]["title"], "礁石之晨")
            self.assertEqual(by_station["TP"]["authorization"]["grant_id"], "T-TW-2")
            self.assertTrue(by_station["TP"]["credential"]["valid"])
            sh_check = app.dispatch("verify-tour-credential",
                                    {"receipt": "tour:T-TOUR-1:SH", "on": "2027-04-11"})[0]
            self.assertFalse(sh_check["valid"])
            self.assertEqual(sh_check["reason"], "license_revoked")
            tp_check = app.dispatch("verify-tour-credential",
                                     {"receipt": "tour:T-TOUR-1:TP", "on": "2027-04-19"})[0]
            self.assertTrue(tp_check["valid"])

    def test_tour_fixture_runs_through_cli_demo(self):
        with TemporaryDirectory() as directory:
            db_path = Path(directory) / "cli-tour.sqlite3"
            completed = subprocess.run(
                [sys.executable, "-m", "service", "--db", str(db_path),
                 "demo", "--scenario", str(REPO_ROOT / "fixtures" / "tour.json")],
                cwd=REPO_ROOT, check=False, capture_output=True, text=True,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            payload = json.loads(completed.stdout)
            self.assertEqual(payload["passed"], 27)
