"""Database models. Money is Decimal with two places; dates are plain dates."""
import datetime as dt

from flask_sqlalchemy import SQLAlchemy

db = SQLAlchemy()
Money = db.Numeric(12, 2)


class User(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(255), unique=True, nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    failed_logins = db.Column(db.Integer, default=0, nullable=False)
    locked_until = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, default=dt.datetime.utcnow)


class Setting(db.Model):
    key = db.Column(db.String(64), primary_key=True)
    value = db.Column(db.Text)


class Site(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), unique=True, nullable=False)
    no_gas = db.Column(db.Boolean, default=False)  # no gas supply to any unit, so no gas safety certificate is needed
    aliases = db.Column(db.String(200))  # short names people use for the site, comma separated; used to match repair jobs to it
    units = db.relationship("Unit", back_populates="site", order_by="Unit.name")


class Unit(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    lv_id = db.Column(db.Integer, unique=True)
    site_id = db.Column(db.Integer, db.ForeignKey("site.id"), nullable=False)
    name = db.Column(db.String(200), nullable=False)
    address = db.Column(db.String(400))
    postcode = db.Column(db.String(20))
    lettable = db.Column(db.Boolean, default=True, nullable=False)  # superseded by category; kept for old databases
    category = db.Column(db.String(20), default="long_let")  # long_let | short_let | commercial | not_let
    archived = db.Column(db.Boolean, default=False, nullable=False)
    void_note = db.Column(db.String(200))  # while the unit is empty: where it stands, for example "on the market with an agent"
    site = db.relationship("Site", back_populates="units")
    tenancies = db.relationship("Tenancy", back_populates="unit", order_by="Tenancy.start_date.desc()")

    @property
    def current_tenancy(self):
        return next((t for t in self.tenancies if t.status == "current"), None)


tenancy_tenants = db.Table(
    "tenancy_tenants",
    db.Column("tenancy_id", db.Integer, db.ForeignKey("tenancy.id"), primary_key=True),
    db.Column("contact_id", db.Integer, db.ForeignKey("contact.id"), primary_key=True),
)


class Contact(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    lv_id = db.Column(db.Integer, unique=True)
    display_name = db.Column(db.String(200), nullable=False)
    company = db.Column(db.String(200))
    email = db.Column(db.String(255))
    phone = db.Column(db.String(60))
    address = db.Column(db.String(400))
    tags = db.Column(db.String(200))
    notes = db.Column(db.Text)
    archived = db.Column(db.Boolean, default=False, nullable=False)
    tenancies = db.relationship("Tenancy", secondary=tenancy_tenants, back_populates="tenants")


class Tenancy(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    lv_id = db.Column(db.Integer, unique=True)
    unit_id = db.Column(db.Integer, db.ForeignKey("unit.id"), nullable=False)
    tenancy_type = db.Column(db.String(40), default="ast")
    status = db.Column(db.String(20), default="current", nullable=False)  # current | ended
    start_date = db.Column(db.Date)
    fixed_term_end = db.Column(db.Date)
    end_date = db.Column(db.Date)
    rent_amount = db.Column(Money)
    rent_every = db.Column(db.Integer, default=1)
    rent_period = db.Column(db.String(10), default="month")  # week | month | year
    rent_anchor = db.Column(db.Date)  # the date the rent cycle is counted from
    next_charge_date = db.Column(db.Date)
    auto_charge = db.Column(db.Boolean, default=True, nullable=False)
    deposit_amount = db.Column(Money)
    deposit_protected = db.Column(db.Boolean, default=False, nullable=False)
    right_to_rent_checked = db.Column(db.Boolean, default=False, nullable=False)
    agreement_signed = db.Column(db.Boolean, default=False, nullable=False)
    notes = db.Column(db.Text)
    notice_served = db.Column(db.Date)  # a notice given to the tenant, for example for rent arrears
    notice_expires = db.Column(db.Date)
    notice_detail = db.Column(db.String(200))
    leaving_on = db.Column(db.Date)  # the tenant has said they are leaving: the date they expect to go
    leaving_note = db.Column(db.String(200))
    unit = db.relationship("Unit", back_populates="tenancies")
    tenants = db.relationship("Contact", secondary=tenancy_tenants, back_populates="tenancies")
    charges = db.relationship("Charge", back_populates="tenancy")

    @property
    def tenant_names(self):
        return " and ".join(c.display_name for c in self.tenants) or "(no tenant recorded)"


class Charge(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    lv_id = db.Column(db.Integer, unique=True)
    tenancy_id = db.Column(db.Integer, db.ForeignKey("tenancy.id"), index=True)
    contact_id = db.Column(db.Integer, db.ForeignKey("contact.id"))
    number = db.Column(db.String(40))
    date = db.Column(db.Date, nullable=False)  # the date it falls due
    period_start = db.Column(db.Date)
    period_end = db.Column(db.Date)
    kind = db.Column(db.String(20), default="rent")  # rent | deposit | other
    description = db.Column(db.String(300))
    amount = db.Column(Money, nullable=False)
    tenancy = db.relationship("Tenancy", back_populates="charges")
    contact = db.relationship("Contact")
    allocations = db.relationship("Allocation", back_populates="charge", cascade="all, delete-orphan")


class BankAccount(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    lv_id = db.Column(db.Integer, unique=True)
    name = db.Column(db.String(200), nullable=False)
    bank = db.Column(db.String(100))
    last4 = db.Column(db.String(4))  # never the full account number
    statement_balance = db.Column(Money)
    statement_date = db.Column(db.Date)


class Payment(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    lv_id = db.Column(db.Integer, unique=True)
    tenancy_id = db.Column(db.Integer, db.ForeignKey("tenancy.id"), index=True)
    contact_id = db.Column(db.Integer, db.ForeignKey("contact.id"))
    bank_account_id = db.Column(db.Integer, db.ForeignKey("bank_account.id"))
    date = db.Column(db.Date, nullable=False)
    amount = db.Column(Money, nullable=False)
    reference = db.Column(db.String(300))
    method = db.Column(db.String(40), default="bank")
    tenancy = db.relationship("Tenancy")
    contact = db.relationship("Contact")
    bank_account = db.relationship("BankAccount")
    allocations = db.relationship("Allocation", back_populates="payment", cascade="all, delete-orphan")


class Allocation(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    payment_id = db.Column(db.Integer, db.ForeignKey("payment.id"), nullable=False, index=True)
    charge_id = db.Column(db.Integer, db.ForeignKey("charge.id"), nullable=False, index=True)
    amount = db.Column(Money, nullable=False)
    payment = db.relationship("Payment", back_populates="allocations")
    charge = db.relationship("Charge", back_populates="allocations")


class BankLine(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    account_id = db.Column(db.Integer, db.ForeignKey("bank_account.id"), nullable=False, index=True)
    date = db.Column(db.Date, nullable=False)
    amount = db.Column(Money, nullable=False)  # positive = money in, negative = money out
    description = db.Column(db.String(400))
    status = db.Column(db.String(20), default="unmatched", nullable=False)  # unmatched | matched | ignored
    payment_id = db.Column(db.Integer, db.ForeignKey("payment.id"))
    fingerprint = db.Column(db.String(64), unique=True, nullable=False)
    short_let_income_id = db.Column(db.Integer, db.ForeignKey("short_let_income.id"))
    account = db.relationship("BankAccount")
    payment = db.relationship("Payment")
    short_let_income = db.relationship("ShortLetIncome")


class ShortLetIncome(db.Model):
    """Income from a site's short-let units (for example Airbnb), held against the group as a whole rather than a tenancy."""
    id = db.Column(db.Integer, primary_key=True)
    site_id = db.Column(db.Integer, db.ForeignKey("site.id"), nullable=False, index=True)
    date = db.Column(db.Date, nullable=False)
    amount = db.Column(Money, nullable=False)
    source = db.Column(db.String(100))
    reference = db.Column(db.String(300))
    bank_account_id = db.Column(db.Integer, db.ForeignKey("bank_account.id"))
    site = db.relationship("Site")
    bank_account = db.relationship("BankAccount")


class ComplianceItem(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    lv_key = db.Column(db.String(60), unique=True)
    kind = db.Column(db.String(20), default="certificate", nullable=False)  # certificate | insurance
    category = db.Column(db.String(100), nullable=False)
    site_id = db.Column(db.Integer, db.ForeignKey("site.id"))
    unit_id = db.Column(db.Integer, db.ForeignKey("unit.id"))
    expiry_date = db.Column(db.Date)
    supplier = db.Column(db.String(200))
    reference = db.Column(db.String(200))
    notes = db.Column(db.Text)
    link = db.Column(db.String(900))  # where the document itself is kept, for example its Dropbox address; the file is not stored here
    archived = db.Column(db.Boolean, default=False, nullable=False)
    site = db.relationship("Site")
    unit = db.relationship("Unit")


class Job(db.Model):
    """A repair or maintenance job. A job can be linked to a task in an Asana project; the two are then kept in step in both directions."""
    id = db.Column(db.Integer, primary_key=True)
    source_key = db.Column(db.String(60), unique=True)  # the Asana task id when the job came from Asana
    title = db.Column(db.String(300), nullable=False)
    detail = db.Column(db.Text)
    site_id = db.Column(db.Integer, db.ForeignKey("site.id"))
    unit_id = db.Column(db.Integer, db.ForeignKey("unit.id"))
    priority = db.Column(db.String(20), default="routine")  # emergency | urgent | routine
    status = db.Column(db.String(20), default="open")  # open | done
    reported = db.Column(db.Date)
    due = db.Column(db.Date)
    completed = db.Column(db.Date)
    assignee = db.Column(db.String(100))
    contractor = db.Column(db.String(200))
    cost = db.Column(Money)
    link = db.Column(db.String(900))  # where the job is tracked outside this app, for example its Asana task
    notes = db.Column(db.Text)
    gone = db.Column(db.Boolean, default=False)  # the linked Asana task is no longer in the project
    site = db.relationship("Site")
    unit = db.relationship("Unit")


class Document(db.Model):
    """An index of documents held elsewhere (for example in Dropbox). Files are not stored in this app."""
    id = db.Column(db.Integer, primary_key=True)
    lv_id = db.Column(db.Integer, unique=True)
    name = db.Column(db.String(300), nullable=False)
    folder = db.Column(db.String(400))
    location = db.Column(db.String(600))
    size_kb = db.Column(db.Integer)
    created = db.Column(db.Date)
    signed = db.Column(db.Boolean, default=False, nullable=False)


class Audit(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    at = db.Column(db.DateTime, default=dt.datetime.utcnow, index=True)
    user_email = db.Column(db.String(255))
    action = db.Column(db.String(60), nullable=False)
    detail = db.Column(db.Text)
