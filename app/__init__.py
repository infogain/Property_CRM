"""GAIN: a rent ledger and lettings manager. Application factory."""
import datetime as dt
import hmac
import os
import secrets

from flask import Flask, g, jsonify, redirect, request, session, url_for
from flask_wtf.csrf import CSRFProtect
from sqlalchemy import inspect, text
from werkzeug.security import generate_password_hash

from .models import User, db

csrf = CSRFProtect()
PUBLIC_ENDPOINTS = {"main.login", "main.healthz", "static", "raise_charges_task", "backup_task", "sync_jobs_task"}


def _database_url():
    url = os.environ.get("DATABASE_URL", "sqlite:///crm.db")
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    return url


def create_app(test_config=None):
    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=os.environ.get("SECRET_KEY") or secrets.token_hex(32),
        SQLALCHEMY_DATABASE_URI=_database_url(),
        SQLALCHEMY_ENGINE_OPTIONS={"pool_pre_ping": True},
        MAX_CONTENT_LENGTH=25 * 1024 * 1024,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=not os.environ.get("INSECURE_COOKIES"),
        PERMANENT_SESSION_LIFETIME=dt.timedelta(hours=12),
        AUTO_CHARGE=os.environ.get("AUTO_CHARGE", "1") != "0",
    )
    if test_config:
        app.config.update(test_config)
    db.init_app(app)
    csrf.init_app(app)

    from . import backup, services
    from .views import bp, register_filters
    app.register_blueprint(bp)
    register_filters(app)

    with app.app_context():
        db.create_all()
        _ensure_columns()
        _bootstrap_admin()

    @app.before_request
    def require_login():
        g.user_email = session.get("email")
        if request.endpoint in PUBLIC_ENDPOINTS or request.endpoint is None:
            return None
        if not session.get("uid"):
            return redirect(url_for("main.login", next=request.path if request.method == "GET" else None))
        if app.config["AUTO_CHARGE"] and services.get_setting("auto_charge", "on") == "on" and services.get_setting("last_charge_run") != services.today().isoformat():
            services.raise_due_charges()
            db.session.commit()
        backup.daily_backup_if_due()
        return None

    @app.after_request
    def security_headers(resp):
        resp.headers.setdefault("Content-Security-Policy", "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'; form-action 'self'; base-uri 'self'")
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
        resp.headers.setdefault("Cache-Control", "no-store")
        return resp

    @app.post("/tasks/raise-charges")
    @csrf.exempt
    def raise_charges_task():
        """For a scheduled job: POST with the X-Task-Token header set to the TASK_TOKEN environment variable."""
        token = os.environ.get("TASK_TOKEN")
        if not token or not hmac.compare_digest(request.headers.get("X-Task-Token", ""), token):
            return jsonify(error="forbidden"), 403
        made = services.raise_due_charges()
        db.session.commit()
        return jsonify(raised=len(made))

    @app.post("/tasks/sync-jobs")
    @csrf.exempt
    def sync_jobs_task():
        """For a scheduled job: POST with the X-Task-Token header to refresh repair jobs from Asana."""
        from . import asana
        token = os.environ.get("TASK_TOKEN")
        if not token or not hmac.compare_digest(request.headers.get("X-Task-Token", ""), token):
            return jsonify(error="forbidden"), 403
        if not asana.ready():
            return jsonify(error="Asana is not set up"), 400
        try:
            result = asana.sync()
            db.session.commit()
            return jsonify(result)
        except Exception as e:  # noqa: BLE001
            db.session.rollback()
            return jsonify(error=str(e)), 502

    @app.post("/tasks/backup")
    @csrf.exempt
    def backup_task():
        """For a scheduled job: POST with the X-Task-Token header to save a backup to Dropbox."""
        token = os.environ.get("TASK_TOKEN")
        if not token or not hmac.compare_digest(request.headers.get("X-Task-Token", ""), token):
            return jsonify(error="forbidden"), 403
        try:
            name, size = backup.run_backup()
            db.session.commit()
            return jsonify(saved=name, bytes=size)
        except Exception as e:  # noqa: BLE001
            db.session.rollback()
            return jsonify(error=str(e)), 500

    return app


def _ensure_columns():
    """Add any column the code now expects but an existing database lacks. New tables are made by create_all."""
    insp = inspect(db.engine)
    for table in db.metadata.sorted_tables:
        have = {c["name"] for c in insp.get_columns(table.name)}
        for col in table.columns:
            if col.name not in have:
                db.session.execute(text(f'ALTER TABLE "{table.name}" ADD COLUMN "{col.name}" {col.type.compile(db.engine.dialect)}'))
    db.session.execute(text("UPDATE unit SET category = CASE WHEN lettable THEN 'long_let' ELSE 'not_let' END WHERE category IS NULL"))
    db.session.commit()


def _bootstrap_admin():
    """Create the first user from ADMIN_EMAIL and ADMIN_PASSWORD. There is no public sign-up."""
    email, password = os.environ.get("ADMIN_EMAIL"), os.environ.get("ADMIN_PASSWORD")
    if not email or not password or User.query.first():
        return
    if len(password) < 12:
        raise RuntimeError("ADMIN_PASSWORD must be at least 12 characters")
    db.session.add(User(email=email.strip().lower(), password_hash=generate_password_hash(password)))
    db.session.commit()
