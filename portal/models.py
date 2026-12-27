from datetime import timedelta
from uuid import uuid4

from django.conf import settings
from django.db import models
from django.utils import timezone


class Tenant(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    name = models.CharField(max_length=48, unique=True)
    character = models.CharField(max_length=32)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                              on_delete=models.PROTECT, related_name="game_accounts")
    alias = models.CharField(max_length=48, null=True, blank=True)
    enabled = models.BooleanField(default=True)
    device = models.CharField(max_length=100, null=True, unique=True)
    label = models.CharField(max_length=128, blank=True)
    original = models.BooleanField(default=False)
    signature = models.BinaryField(null=True)
    profile = models.JSONField(default=dict)
    provider = models.CharField(
        max_length=16, default="clousd", choices=(("clousd", "Clousd"), ("vmos", "VMOSCloud"), ("adb", "ADB"))
    )
    enrollee = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="pending_phones",
    )
    activities = models.JSONField(default=dict)
    handover = models.JSONField(default=dict)
    preferences = models.JSONField(default=dict)
    revision = models.PositiveIntegerField(default=1)
    limit = models.PositiveSmallIntegerField(default=20)
    phone_state = models.JSONField(default=dict)
    created = models.DateTimeField(auto_now_add=True)

    @property
    def display_character(self):
        return self.character or self.alias or ""

    @property
    def folder(self):
        return settings.STATE / "tenants" / self.pk.hex

    @property
    def cloud_setup(self):
        if (
            self.provider != "clousd"
            or self.original
            or self.signature
            or not self.handover.get("cloud_key")
            or self.handover.get("previous")
        ):
            return ""
        if self.device:
            return "assigned"
        return "locate" if self.handover.get("submitted") else "new"

    @property
    def pool(self):
        return self.handover.get("pool", {}) if self.provider == "vmos" else {}

    @property
    def removing(self):
        return bool(self.handover.get("removing") or self.pool.get("removing"))

    @property
    def confirmed_personal_transfer(self):
        lease = self.handover.get("vmos", {})
        return bool(self.owner_id and self.owner_id == self.pool.get("owner")
                    and self.pool.get("automatic") and self.pool.get("saved")
                    and not self.pool.get("bound") and not lease.get("imported")
                    and lease.get("restored") and lease.get("transfer_sent")
                    and lease.get("transfer_confirmed"))

    @property
    def vmos_setup(self):
        if self.pool:
            if self.pool.get("bound"):
                return ""
            return "assigned" if self.handover.get("vmos", {}).get("restored") else "pool"
        if self.provider != "vmos" or not (self.handover.get("vmos") and
                                           (not self.signature or self.handover.get("previous"))):
            return ""
        lease = self.handover["vmos"]
        if lease.get("imported"):
            return "existing"
        if lease.get("restored"):
            return "assigned"
        if lease.get("clone_sent"):
            return "restoring" if lease.get("batch") else "uncertain"
        return "locate" if lease.get("submitted") else "new"

    @property
    def can_switch_vmos(self):
        return bool(self.provider == "clousd" and self.reserved and not self.signature and
                    not self.original and not self.handover.get("previous") and
                    (self.can_release and not self.handover.get("submitted") or
                     self.device and self.phone_state.get("state") == "stopped"))

    @property
    def check_old_phone(self):
        return bool(self.provider == "clousd" and self.device and self.reserved and not self.signature
                    and not self.original and not self.handover.get("previous") and not self.can_switch_vmos)

    @property
    def managed_play(self):
        return bool(self.cloud_setup and self.handover.get("managed_play") is True)

    @property
    def reserved(self):
        return bool(
            self.cloud_setup or self.vmos_setup or (self.device and (not self.signature or self.handover.get("previous")))
        )

    @property
    def can_release(self):
        if self.pool or not self.reserved:
            return False
        if not self.handover.get("started") or self.vmos_setup == "existing":
            return True
        if self.provider == "vmos":
            from .vmos_access import lease_ended
            return lease_ended(self)
        return False

    class Meta:
        ordering = ["created"]
        constraints = [
            models.UniqueConstraint(
                fields=["original"], condition=models.Q(original=True), name="one_initial_profile"
            )
        ]


class Membership(models.Model):
    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name="members")
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="memberships"
    )
    operate = models.BooleanField(default=False)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["tenant", "user"], name="unique_membership")]


class Ticket(models.Model):
    digest = models.CharField(max_length=64, primary_key=True)
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    expires = models.DateTimeField()
    bootstrap = models.BooleanField(default=False)


class MCPToken(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, primary_key=True, on_delete=models.CASCADE)
    digest = models.CharField(max_length=64, unique=True, editable=False)
    auth_hash = models.CharField(max_length=64, editable=False)


class MCPTestGrant(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, primary_key=True, on_delete=models.CASCADE)
    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE)
    digest = models.CharField(max_length=64, unique=True, editable=False)
    auth_hash = models.CharField(max_length=64, editable=False)
    stage_ids = models.JSONField()
    rounds = models.PositiveSmallIntegerField()
    budget_micro_usd = models.PositiveBigIntegerField(null=True)
    pool_grant = models.CharField(max_length=32, null=True, editable=False)
    expires = models.DateTimeField(null=True)
    all_stages = models.BooleanField(default=False, db_default=False)
    scan_events = models.BooleanField(default=False, db_default=False)
    sync_role = models.BooleanField(default=False, db_default=False)
    job_ids = models.JSONField(default=list)

    @property
    def actions(self):
        return ["run"] + (["events"] if self.scan_events else []) + (["sync"] if self.sync_role else [])

    @property
    def used_rounds(self):
        if self.scan_events or self.sync_role:
            return self.rounds * Job.objects.filter(pk__in=self.job_ids, action="run", tenant_id=self.tenant_id,
                                                   actor_id=self.user_id).count()
        return self.rounds * len(self.job_ids)


class Throttle(models.Model):
    digest = models.CharField(max_length=64, primary_key=True)
    since = models.DateTimeField(default=timezone.now)
    attempts = models.PositiveSmallIntegerField(default=0)


class Job(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    tenant = models.ForeignKey(Tenant, on_delete=models.PROTECT, related_name="jobs")
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    action = models.CharField(max_length=16)
    request_key = models.UUIDField(default=uuid4)
    active = models.BooleanField(default=True)
    result = models.CharField(max_length=20, default="pending")
    detail = models.JSONField(default=dict)
    stop = models.CharField(max_length=12, blank=True)
    options = models.JSONField(default=dict)
    command = models.CharField(max_length=12, blank=True)
    execution = models.CharField(max_length=128, blank=True)
    created = models.DateTimeField(default=timezone.now)
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created"]
        constraints = [
            models.UniqueConstraint(
                fields=["tenant"], condition=models.Q(active=True), name="one_active_job_per_tenant"
            ),
            models.UniqueConstraint(fields=["tenant", "request_key"], name="unique_job_nonce"),
        ]
        indexes = [models.Index(fields=["tenant", "-created"])]


class Audit(models.Model):
    who = models.CharField(max_length=150)
    event = models.CharField(max_length=60)
    tenant = models.ForeignKey(Tenant, null=True, on_delete=models.SET_NULL)
    note = models.CharField(max_length=140, blank=True)
    at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-id"]


class Dispatch(models.Model):
    execution = models.CharField(max_length=128, blank=True)
    updated = models.DateTimeField(default=timezone.now)
    inventory_pending = models.BooleanField(default=False)
    inventory_at = models.DateTimeField(null=True)
    inventory = models.JSONField(default=list, null=True)
    vmos_pending = models.BooleanField(default=False)
    vmos_at = models.DateTimeField(null=True)
    vmos_inventory = models.JSONField(null=True)


class VisualTransition(models.Model):

    MAX_FAILURES = 2
    FRESH_FOR = timedelta(days=30)

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name="transitions")
    scope = models.CharField(max_length=64)
    cue = models.CharField(max_length=24)
    action = models.CharField(max_length=24)
    successor = models.CharField(max_length=24)
    vector = models.BinaryField()
    verified = models.DateTimeField(auto_now=True)
    game_version = models.CharField(max_length=64, default="", db_default="")
    success_count = models.PositiveIntegerField(default=1, db_default=1)
    failure_count = models.PositiveIntegerField(default=0, db_default=0)
    consecutive_failures = models.PositiveIntegerField(default=0, db_default=0)
    expires_at = models.DateTimeField(null=True)

    @classmethod
    def active(cls, tenant, now=None, *, version=None, shared=False):
        from .game_memory import game_version

        now = now or timezone.now()
        if tenant is None:
            if not version or not version.strip():
                return cls.objects.none()
            rows = cls.objects.filter(tenant__enabled=True, tenant__provider="vmos")
            rows = rows.filter(scope__startswith="g:") if shared else rows.filter(scope="vmos-menu", vector=b"")
        else:
            rows = tenant.transitions
        return rows.filter(
            models.Q(expires_at__isnull=True) | models.Q(expires_at__gt=now),
            game_version=game_version(tenant) if version is None else version,
            success_count__gt=0, verified__gt=now - cls.FRESH_FOR, consecutive_failures__lt=cls.MAX_FAILURES,
        )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "scope", "cue", "action", "successor"], name="unique_visual_transition"
            )
        ]
        indexes = [models.Index(fields=["tenant", "-verified"])]


class PoolSlot(models.Model):
    id = models.UUIDField(primary_key=True, editable=False)
    sponsor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT,
                              related_name="private_slots")
    approved_until = models.DateTimeField(null=True)
    days = models.PositiveSmallIntegerField()
    sku = models.PositiveIntegerField()
    price = models.PositiveIntegerField()
    template = models.CharField(max_length=64)
    state = models.CharField(max_length=16, default="busy")
    device = models.CharField(max_length=100, unique=True, null=True)
    expires = models.DateTimeField(null=True)
    tenant = models.OneToOneField(Tenant, null=True, on_delete=models.PROTECT)
    job = models.OneToOneField(Job, null=True, on_delete=models.PROTECT)
    receipt = models.JSONField(default=dict)
    updated = models.DateTimeField(auto_now=True)


class PoolCredential(models.Model):
    tenant = models.OneToOneField(Tenant, primary_key=True, on_delete=models.CASCADE)
    lookup_tag = models.CharField(max_length=64, unique=True, null=True, editable=False)
    transfer_code = models.CharField(max_length=96, null=True, editable=False)
    transfer_password = models.CharField(max_length=96, null=True, editable=False)
    grant = models.CharField(max_length=32, null=True, editable=False)
    account_tag = models.CharField(max_length=64, unique=True, null=True, editable=False)
    sealed = models.BinaryField(null=True)

    class Meta:
        constraints = [models.CheckConstraint(
            name="pool_credential_storage",
            condition=(
                models.Q(sealed__isnull=False, account_tag__isnull=False, grant__isnull=True,
                         transfer_code__isnull=True, transfer_password__isnull=True) |
                models.Q(sealed__isnull=True, account_tag__isnull=True, grant__isnull=False,
                         transfer_code__isnull=False, transfer_password__isnull=False, lookup_tag__isnull=False)
            ),
        )]


class MasterImage(models.Model):
    @classmethod
    def blocked(cls):
        return cls.objects.filter(pk=1, update_required=True).exists()

    id = models.PositiveSmallIntegerField(primary_key=True, default=1)
    state = models.CharField(max_length=24, default="idle")
    step = models.CharField(max_length=32, default="")
    revision = models.PositiveIntegerField(default=0)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    execution = models.CharField(max_length=128, blank=True)
    current = models.JSONField(default=dict)
    previous = models.JSONField(default=dict)
    pending = models.JSONField(default=dict)
    cleanup = models.JSONField(default=dict)
    update_required = models.BooleanField(default=False)
    blocked_version = models.PositiveBigIntegerField(null=True, blank=True)
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.CheckConstraint(condition=models.Q(id=1), name="master_image_singleton")]


class ScreenIncident(models.Model):
    job = models.ForeignKey(Job, on_delete=models.CASCADE, related_name="screen_incidents")
    phase = models.SlugField(max_length=32, db_index=False)
    created = models.DateTimeField(default=timezone.now)
    updated = models.DateTimeField(auto_now=True)
    attempts = models.PositiveIntegerField(default=0)
    decisions = models.JSONField(default=list)
    screenshot = models.BinaryField(null=True)

    class Meta:
        ordering = ["-created", "-id"]
        indexes = [
            models.Index(fields=["job", "-created"], name="incident_job_created"),
            models.Index(fields=["created"], condition=models.Q(screenshot__isnull=False),
                         name="incident_image_age"),
        ]


class Knowledge(models.Model):
    transition = models.OneToOneField(VisualTransition, on_delete=models.CASCADE, related_name="knowledge")
    subject = models.CharField(max_length=80, blank=True)
    relation = models.CharField(max_length=80, blank=True)
    object = models.CharField(max_length=80, blank=True)
    target = models.CharField(max_length=80, blank=True)
    bound = models.CharField(max_length=64, blank=True)
    example = models.CharField(max_length=64, blank=True)
    template = models.BinaryField(default=bytes)
    variation = models.BinaryField(null=True)
    offset = models.JSONField(default=list)
    duration_ms = models.PositiveIntegerField(default=0)


class StageKnowledge(models.Model):
    game_version = models.CharField(max_length=64)
    stage = models.CharField(max_length=64)
    stp = models.PositiveSmallIntegerField(null=True)
    pending_stp = models.PositiveSmallIntegerField(null=True)
    expires_at = models.DateTimeField(null=True)
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["game_version", "stage"], name="unique_stage_build")
        ]
