from app.config import settings
from app.models import accounting as m
from app.routers import accounting_audit
from app.services import access, features
from app.services.accounting import audit, rls, schema

NEW = ("aa_mail_threads", "aa_mail_messages", "aa_mail_reads", "aa_billing_schedules",
       "aa_billing_statements", "aa_payment_methods")


def test_new_tables_are_firm_scoped():
    assert set(NEW) <= set(rls._FIRM_TABLES)


def test_feature_keys_registered():
    assert {"mail", "billing"} <= set(features.KEYS)
    assert {"mail", "billing"} <= set(access.PERSONAL_KEYS)


def test_additive_columns_present():
    sql = "\n".join(schema.column_statements())
    for col in ("mail_handle", "mail_handle_aliases", "billing_name", "billing_address", "billing_tin",
                "statement_prefix", "next_statement_no", "default_due_days"):
        assert f"aa_firm_settings ADD COLUMN IF NOT EXISTS {col}" in sql
    assert "aa_uploads ADD COLUMN IF NOT EXISTS source" in sql
    assert "uq_aa_firm_mail_handle" in sql


def test_audit_entities():
    new = {"mail_thread", "mail_message", "billing_schedule", "billing_statement", "payment_method"}
    assert new <= audit.ENTITIES
    assert {e: accounting_audit.ENTITY_AREA[e] for e in new} == {
        "mail_thread": "mail", "mail_message": "mail", "billing_schedule": "billing",
        "billing_statement": "billing", "payment_method": "billing"}


def test_models_match_tables():
    assert {m.AAMailThread.__tablename__, m.AAMailMessage.__tablename__, m.AAMailRead.__tablename__,
            m.AABillingSchedule.__tablename__, m.AABillingStatement.__tablename__,
            m.AAPaymentMethod.__tablename__} == set(NEW)
    assert m.AAUpload.source.default.arg == "drop"
    assert m.AAFirmSettings.statement_prefix.default.arg == "BS-"


def test_config_defaults():
    assert type(settings).model_fields["inbound_secret"].default == ""
    assert type(settings).model_fields["mail_domain"].default == "autoaccounting.ph"
    assert settings.public_app_url == settings.allowed_origins[0]


def test_mail_handle_directory_is_global():
    assert "aa_mail_handles" not in rls._FIRM_TABLES
    assert [c.name for c in m.AAMailHandle.__table__.primary_key.columns] == ["handle"]
