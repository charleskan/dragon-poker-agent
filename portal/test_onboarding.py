"""Offline player setup, covering the web request, dispatch, worker and protected prompts."""
import base64
from datetime import timedelta
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from django.contrib.auth.models import User
from django.db import transaction
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from drapo.registration import Unrecognized
from . import dispatch, jobs
from .imports import occupied
from .models import Audit, Job, Membership
from .provision import SetupError
from .tests import fixtures, launch_data, send, synthetic_identity, url
from .test_vmos_cloud import Offline
from .views import snapshot
from .vmos_access import can_link
from .vmos_delivery import Delivery
from .vmos_runtime import Rental
from .vmos_visit import VmosVisit


def yesterday():
    return (timezone.now() - timedelta(days=1)).isoformat()


def legacy_grant(t, user, admin, cloud):
    """A reservation already issued by the previous release, before self-service."""
    from uuid import uuid4
    member = Membership.objects.get(user=user, tenant=t, operate=True)
    order = "dp" + uuid4().hex
    template = cloud.offer()["template"]
    grant = dict(admin=admin.pk, member=user.pk, membership=member.pk, tenant=str(t.pk),
                 order=order, template=template, price=100,
                 until=(timezone.now()+timedelta(hours=1)).isoformat())
    t.provider, t.enrollee, t.label = "vmos", user, "VMOS · legacy"
    t.handover.update(vmos=dict(order=order, template=template, grant=grant))
    t.save()


@override_settings(CLOUD=True, LOCAL=False)
class PlayerSetup(TestCase):
    def setUp(self):
        fixtures(self)
        self.cloud = Offline()
        self.enterContext(patch("portal.dispatch.vmos_catalogue", side_effect=self.cloud.catalogue))
        self.invoke = self.enterContext(patch("portal.dispatch.invoke"))
        self.observer = Client()
        other = User.objects.create_user("colleague")
        Membership.objects.create(tenant=self.t, user=other, operate=True)
        self.observer.force_login(other)

    def reserve(self):
        legacy_grant(self.t, self.u, self.owner, self.cloud)

    def launch(self):
        req = launch_data(self.t, "link")
        reply = send(self.client, url(self.t, "launch"), req)
        self.assertEqual(reply.status_code, 200, reply.content)
        repeated = send(self.client, url(self.t, "launch"), req)
        self.assertEqual(repeated.json()["job"], reply.json()["job"])
        self.assertNotIn(self.t.handover["vmos"]["order"], str(reply.json()))
        return Job.objects.get(pk=reply.json()["job"])

    def start(self):
        self.launch()
        with transaction.atomic():
            job, = dispatch._claim("worker", 4)
        self.t.refresh_from_db()
        runner = SimpleNamespace(stop=self.cloud.stop, action="link", execution=job.execution,
                                 job_id=job.pk, tenant=self.t, update=Mock(), new_identity=synthetic_identity(),
                                 activities=None, quests={})
        return job, Rental(self.t, runner, self.cloud)

    def test_delegated_rental_endpoint_retired(self):
        data = dict(revision=self.t.revision, device="new", provider="vmos", owner=self.u.pk)
        for user in (self.admin, self.client):
            for extra in ({}, {"fundVmos": True}, {"fundVmos": False}, {"grantOperator": True}):
                self.assertIn(send(user, url(self.t, "reserve"), {**data, **extra}).status_code, (400, 403))
        self.t.refresh_from_db()
        self.assertFalse(self.t.reserved)
        self.invoke.assert_not_called()
        self.assertFalse(self.cloud.submissions)

    def test_one_assignment_survives_an_interrupted_order_and_resume(self):
        self.t.handover = {"retired": ["legacy"]}
        self.reserve()
        self.assertIn("legacy", occupied())
        self.assertTrue(can_link(self.u, self.t))
        self.assertFalse(can_link(self.owner, self.t))
        self.assertEqual(send(self.admin, url(self.t, "reserve"),
                              dict(provider="vmos", device="new", owner=self.owner.pk,
                                   revision=self.t.revision)).status_code, 409)
        for who in (self.admin, self.observer):
            self.assertEqual(send(who, url(self.t, "launch"), launch_data(self.t, "link")).status_code, 403)
        for field in ("rentVmos", "createCloud", "vmosTransfer", "vmosDownload", "fundVmos"):
            self.assertIn(send(self.client, url(self.t, "launch"),
                               launch_data(self.t, "link", **{field: True})).status_code, (400, 403))
        self.invoke.assert_not_called()
        self.cloud.lost_order = True
        job, rental = self.start()
        self.assertTrue(all(job.options[k] for k in ("rentVmos", "vmosTransfer", "vmosDownload")))
        with self.assertRaises(SetupError):
            rental.prepare()
        job.active = False
        job.save()
        self.cloud.lost_order = False
        self.t.refresh_from_db()
        self.assertEqual(self.t.vmos_setup, "locate")
        job, rental = self.start()
        self.assertFalse(job.options["rentVmos"])
        rental.prepare()
        rental.update(transfer_sent=True)
        rental.update(download_sent=True)
        job.active = False
        job.save()
        self.t.refresh_from_db()
        job, rental = self.start()
        self.assertFalse(any(job.options[k] for k in ("rentVmos", "vmosTransfer", "vmosDownload")))
        rental.prepare()
        self.assertEqual(self.client.get(url(self.t, "transfer")).status_code, 409)
        for key in ("transfer_sent", "download_sent", "submitted"):
            with self.assertRaises(SetupError):
                rental.update(**{key: True})
        jobs.persist(job, rental.runner, "end", {"result": "success"}, {"state": "leased"}, self.t.profile)
        self.t.refresh_from_db()
        self.assertTrue(self.t.signature)
        self.assertIsNone(self.t.enrollee_id)
        self.assertNotIn("grant", self.t.handover["vmos"])
        self.assertEqual([k for k, _ in self.cloud.submissions], ["createMoneyOrder", "clonePadBackup"])
        self.assertFalse(self.cloud.submissions[0][1]["autoRenew"])

    def test_pending_input_survives_the_restore_request_only_for_the_same_running_job(self):
        self.reserve()
        job, rental = self.start()
        provider = self.cloud.post
        observed = []

        def during_restore(name, **data):
            if name == "clonePadBackup":
                self.t.refresh_from_db()
                self.assertEqual(self.t.vmos_setup, "uncertain")
                current = Job.objects.defer("options").get(pk=job.pk)
                observed.append(current.pk)
                self.assertFalse(can_link(self.u, self.t))
                self.assertTrue(can_link(self.u, self.t, current_job=current))
                self.assertNotIn("options", current.__dict__)
                frame, _ = snapshot(self.u, str(self.t.pk))
                detail = self.client.get(url(self.t)).json()
                card = next(g for g in frame["games"] if g["id"] == str(self.t.pk))
                for view in (card, frame["progress"], detail):
                    self.assertTrue(view["canLink"] and view["canTransfer"])
                self.assertFalse(snapshot(self.owner, str(self.t.pk))[0]["progress"]["canLink"])
                for field, value in (("active", False), ("stop", "stop"), ("execution", ""),
                                     ("result", "error"), ("actor_id", self.owner.pk),
                                     ("tenant_id", self.other.pk), ("action", "preview")):
                    with patch.object(current, field, value):
                        self.assertFalse(can_link(self.u, self.t, current_job=current))
                self.assertEqual(self.client.get(url(self.t, "transfer")).status_code, 409)
                with self.assertRaises(SetupError):
                    rental.update()
            return provider(name, **data)

        with patch.object(self.cloud, "post", side_effect=during_restore):
            rental.prepare()
        self.assertEqual(observed, [job.pk])
        self.assertEqual(self.t.vmos_setup, "assigned")
        self.assertTrue(can_link(self.u, self.t))

    def test_approval_must_be_current_at_launch_claim_and_purchase(self):
        self.reserve()
        lease = self.t.handover["vmos"]
        for field, value in (("until", yesterday()), ("membership", -1), ("price", 200), ("admin", self.u.pk),
                             ("tenant", str(self.other.pk)), ("template", "other"), ("order", "unknown")):
            with patch.dict(lease["grant"], {field: value}):
                self.assertFalse(can_link(self.u, self.t))
        with patch.dict(lease["grant"], until=yesterday()):
            self.t.save()
            self.assertEqual(send(self.client, url(self.t, "launch"),
                                  launch_data(self.t, "link")).status_code, 403)
        self.t.save()
        job = self.launch()
        job.options["allocation"] = "other"
        job.save()
        with transaction.atomic():
            self.assertFalse(dispatch._claim("tampered", 4))
        _, rental = self.start()
        self.owner.is_active = False
        self.owner.save()
        with self.assertRaises(SetupError):
            rental.prepare()
        self.assertFalse(self.cloud.submissions)

    def test_unused_approval_cannot_be_revived_by_reenabling_the_sponsor(self):
        self.reserve()
        job = self.launch()
        other_admin = Client()
        other_admin.force_login(User.objects.create_superuser("other-admin", password=None))
        for active in (False, True):
            response = send(other_admin, "/api/admin/users", {
                "id": self.owner.pk, "role": "admin", "active": active,
            })
            self.assertEqual(response.status_code, 200)
        job.refresh_from_db()
        self.t.refresh_from_db()
        self.assertEqual(job.stop, "stop")
        self.assertFalse(can_link(self.u, self.t))
        self.assertFalse(self.cloud.submissions)

    def test_legacy_cloud_handoffs_remain_admin_only(self):
        self.t.device, self.t.label, self.t.enrollee = "legacy", "Old", self.u
        self.t.handover = {"cloud_key": "old", "started": True, "submitted": True}
        self.t.save()
        response = send(self.client, url(self.t, "launch"), launch_data(self.t, "link", confirmed=True))
        self.assertEqual(response.status_code, 403)
        job = Job.objects.create(tenant=self.t, actor=self.u, action="link", detail={"phase": "handoff"},
                                 options={"revision": self.t.revision})
        self.assertFalse(dispatch._can_start(job))
        self.assertEqual(send(self.client, url(self.t, "ready"),
                              {"job": str(job.pk), "home": True}).status_code, 403)
        self.invoke.assert_not_called()

    def test_permission_changes_invalidate_only_affected_grants(self):
        self.reserve()
        grants = [{"id": str(self.t.pk), "operate": True}, {"id": str(self.other.pk), "operate": False}]
        data = {"id": self.u.pk, "role": "user", "active": True, "tenants": grants}
        self.assertEqual(send(self.admin, "/api/admin/users", data).status_code, 200)
        self.assertTrue(can_link(self.u, self.t))
        job = self.launch()
        grants[0]["operate"] = False
        self.assertEqual(send(self.admin, "/api/admin/users", data).status_code, 200)
        job.refresh_from_db()
        self.assertEqual(job.stop, "stop")
        grants[0]["operate"] = True
        self.assertEqual(send(self.admin, "/api/admin/users", data).status_code, 200)
        self.assertFalse(can_link(self.u, self.t))
        with transaction.atomic():
            self.assertFalse(dispatch._claim("after-grant-change", 4))
        self.assertFalse(self.cloud.submissions)

    @override_settings(COMPONENT="worker")
    def test_encrypted_transfer_and_role_prompts_are_for_the_assigned_player_only(self):
        self.reserve()
        job, rental = self.start()
        rental.prepare()
        delivery = Delivery(self.t, job.pk, job.execution)
        rows = Job.objects.filter(pk=job.pk)

        def ready():
            rows.update(detail=dict(phase="transfer", transferStep="input"))

        def respond(_):
            offer = self.client.get(url(self.t, "transfer")).json()
            key = serialization.load_der_public_key(base64.b64decode(offer["publicKey"]))
            cipher = key.encrypt(b'["sample-key","sample-pass"]', padding.OAEP(
                mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(),
                label=f'drapo-transfer-v1/{job.pk}/{offer["token"]}'.encode("ascii")))
            payload = dict(job=offer["job"], token=offer["token"], cipher=base64.b64encode(cipher).decode(),
                           confirmed=True)
            endpoint = url(self.t, "transfer/submit")
            for who in (self.admin, self.observer):
                self.assertEqual(who.get(url(self.t, "transfer")).status_code, 403)
                self.assertEqual(send(who, endpoint, payload).status_code, 403)
            self.assertEqual(send(self.client, endpoint, {**payload, "password": "sample-pass"}).status_code, 400)
            self.assertEqual(send(self.client, endpoint, payload).status_code, 200)
            self.assertEqual(send(self.client, endpoint, payload).status_code, 409)
            self.assertNotIn("sample-pass", str(rows.get().options))
            self.assertNotIn(payload["cipher"], str(jobs.job_info(rows.get(), False)))

        self.assertEqual(delivery.receive(time.monotonic() + 60, respond, ready), ["sample-key", "sample-pass"])
        self.assertNotIn("transfer", rows.get().options)
        rental.update(transfer_sent=True)
        job.refresh_from_db()
        check = dict(token="example", expires=time.time()+60, device=self.t.device,
                     revision=self.t.revision, tag=base64.b64encode(synthetic_identity().raw).decode())
        rows.update(detail={"phase": "role"}, options={**job.options, "roleCheck": check})
        for who in (self.admin, self.observer):
            self.assertEqual(who.get(url(self.t, "role")).status_code, 403)
        self.assertEqual(self.client.get(url(self.t, "role")).json()["tag"], check["tag"])
        body = dict(job=str(job.pk), token=check["token"], character=self.t.character)
        endpoint = url(self.t, "role/confirm")
        self.assertEqual(send(self.client, endpoint, {**body, "character": "Other"}).status_code, 400)
        self.assertEqual(send(self.client, endpoint, body).status_code, 200)
        self.assertEqual(send(self.client, endpoint, body).status_code, 409)
        self.assertNotIn("sample-pass", str(list(Audit.objects.values_list("note", flat=True))))

    def test_stop_closes_pending_credentials_and_prevents_binding(self):
        self.reserve()
        job, rental = self.start()
        rental.prepare()
        offer = dict(token="short", expires=time.time()+60, execution=job.execution,
                     revision=self.t.revision, device=self.t.device, key="key")
        Delivery(self.t, job.pk, job.execution).publish(offer)
        self.assertEqual(send(self.observer, url(self.t, "cancel"),
                              {"job": str(job.pk), "action": "stop"}).status_code, 403)
        self.assertTrue(dispatch.stop(job.pk, "stop"))
        job.refresh_from_db()
        self.assertNotIn("transfer", job.options)
        self.assertEqual(self.client.get(url(self.t, "transfer")).status_code, 409)
        with self.assertRaises(SetupError):
            rental.update(transfer_sent=True)
        jobs.persist(job, rental.runner, "end", {"result": "success"}, {"state": "leased"}, self.t.profile)
        self.t.refresh_from_db()
        self.assertIsNone(self.t.signature)
        self.assertTrue(self.t.reserved)

    def test_expired_unfinished_lease_can_be_parked_without_new_order(self):
        self.reserve()
        job, rental = self.start()
        rental.prepare()
        self.assertFalse(self.t.can_release)
        job.active = False
        job.save()
        device = self.t.device
        self.t.handover["vmos"]["expires"] = yesterday()
        self.t.save()
        self.assertFalse(can_link(self.u, self.t))
        self.assertTrue(self.t.can_release)
        self.assertEqual(send(self.admin, url(self.t, "reserve"),
                              {"revision": self.t.revision, "release": True}).status_code, 200)
        self.assertIn(device, occupied())
        self.assertEqual(len(self.cloud.submissions), 2)


class ConsoleOnly(TestCase):
    def test_unknown_setup_never_requests_manual_phone_access(self):
        visit = Mock(identity=None)
        visit.rental.lease = {"grant": {"member": 2}}
        visit.runner.vmos_transfer = visit.runner.vmos_download = True
        with patch("portal.vmos_visit.Transfer") as transfer:
            transfer.return_value.run.side_effect = Unrecognized("unsupported")
            with self.assertRaises(Unrecognized):
                VmosVisit.bind(visit)
            transfer.return_value.run.side_effect = None
            visit.advance.side_effect = Unrecognized("unknown")
            with self.assertRaises(Unrecognized):
                VmosVisit.bind(visit)
        visit.manual.assert_not_called()
        visit.confirm_tag.assert_not_called()

    def test_return_from_menu_requires_two_matching_frames_and_identity(self):
        visit = Mock(menu_max_age=VmosVisit.menu_max_age)
        first = Mock()
        second = visit.capture.return_value
        page = ("everyone", {})
        visit.identity.owns.return_value = True
        for mismatch in (("stage", {}), None):
            with patch("portal.vmos_visit.identify", side_effect=[page, mismatch]):
                with self.assertRaises(Unrecognized):
                    VmosVisit.return_from_menu(visit, first)
        with patch("portal.vmos_visit.identify", return_value=page):
            visit.identity.owns.side_effect = [True, False]
            with self.assertRaises(Unrecognized):
                VmosVisit.return_from_menu(visit, first)
            visit.tap.assert_not_called()
            visit.identity.owns.side_effect = None
            self.assertIs(VmosVisit.return_from_menu(visit, first), visit.identity)
            visit.tap.assert_called_once_with(second, (44, 1145), max_age=VmosVisit.menu_max_age)

    def test_import_or_resume_rechecks_home_without_transfer_or_manual_handoff(self):
        for lease in ({"imported": True}, {"grant": {}, "transfer_sent": True, "download_sent": True}):
            visit = Mock(identity=None)
            visit.rental.lease = lease
            visit.return_from_menu.return_value = None
            visit.runner.vmos_transfer = visit.runner.vmos_download = False
            frame = Mock()
            visit.home_pair.return_value = (synthetic_identity(), frame, frame)
            with patch("portal.vmos_visit.Transfer") as transfer:
                VmosVisit.bind(visit)
                transfer.assert_not_called()
            visit.manual.assert_not_called()
            visit.advance.assert_called_once()
            self.assertEqual(visit.home_pair.call_count, 2)
            visit.remember.assert_called_once_with(frame)
