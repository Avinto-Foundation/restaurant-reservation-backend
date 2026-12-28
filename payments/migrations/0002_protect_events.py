from django.db import migrations

PROTECT = """
CREATE FUNCTION payments_refuse_event_change() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'A payment record cannot be changed or deleted.';
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER payment_events_are_permanent
BEFORE UPDATE OR DELETE ON payments_paymentevent
FOR EACH ROW EXECUTE FUNCTION payments_refuse_event_change();
"""

UNPROTECT = """
DROP TRIGGER payment_events_are_permanent ON payments_paymentevent;
DROP FUNCTION payments_refuse_event_change();
"""


class Migration(migrations.Migration):

    dependencies = [
        ('payments', '0001_initial'),
    ]

    operations = [
        migrations.RunSQL(PROTECT, UNPROTECT),
    ]
