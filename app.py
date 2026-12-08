from __future__ import annotations

from datetime import datetime, timedelta
from functools import wraps
from pathlib import Path
from threading import Lock, Thread
import csv
import hmac
import io
import json
import os
import re
import secrets
import time
import uuid
import zipfile
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape

from dotenv import load_dotenv
from flask import Flask, Response, flash, g, jsonify, redirect, render_template, request, send_from_directory, session, url_for
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash
import requests

import user_store
import attendance

SHEET_SESSION = requests.Session()

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")
GOOGLE_SHEET_WEBHOOK = os.getenv("GOOGLE_SHEET_WEBHOOK", "").strip()
MANAGER_LOGIN_PATH = os.getenv("MANAGER_LOGIN_PATH", "/be-review-k4n").strip() or "/be-review-k4n"
if not MANAGER_LOGIN_PATH.startswith("/"):
    MANAGER_LOGIN_PATH = "/" + MANAGER_LOGIN_PATH


def resolve_flask_secret() -> str:
    env = (os.getenv("FLASK_SECRET_KEY") or "").strip()
    if env and env not in {"change-this-to-a-long-random-value", "changeme"}:
        return env
    path = BASE_DIR / "data" / "flask_secret.txt"
    try:
        if path.exists():
            stored = path.read_text(encoding="utf-8").strip()
            if stored:
                return stored
        secret = secrets.token_hex(32)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(secret, encoding="utf-8")
        return secret
    except OSError:
        return secrets.token_hex(32)


app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)
app.secret_key = resolve_flask_secret()
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.getenv("SESSION_COOKIE_SECURE", "1") != "0",
    PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
    MAX_CONTENT_LENGTH=12 * 1024 * 1024,
)

try:
    from flask_limiter import Limiter
except ImportError:  # pragma: no cover
    Limiter = None

def _limiter_key() -> str:
    return request.remote_addr or "unknown"

if Limiter is not None:
    limiter = Limiter(
        key_func=_limiter_key,
        app=app,
        default_limits=[],
        storage_uri="memory://",
    )
else:
    limiter = None


def limit_route(limit_value):
    """Apply Flask-Limiter to POST requests when installed; otherwise no-op.

    limit_value may be a string (e.g. \"10 per minute\") or a callable that
    returns such a string, so limits can change by day of month.
    """
    def decorator(view):
        if limiter is None:
            return view
        return limiter.limit(limit_value, methods=["POST"])(view)
    return decorator


def in_form_batch_window(day: int | None = None) -> bool:
    current = datetime.now().day if day is None else int(day)
    return FORM_BATCH_WINDOW_START_DAY <= current <= FORM_BATCH_WINDOW_END_DAY


def form_daily_limit() -> int:
    return BATCH_FORM_SUBMITS_PER_FP_DAY if in_form_batch_window() else MAX_FORM_SUBMITS_PER_FP_DAY


ROWS_CACHE = {}
CACHE_SECONDS = 60
TRACK_CACHE = {}
TRACK_CACHE_SECONDS = 60
ATTENDANCE_EXPORTS = {}
ATTENDANCE_EXPORT_SECONDS = 1800
ATTENDANCE_REPORT_DIR = BASE_DIR / "data" / "attendance_reports"
RECENT_SUBMISSIONS = {}
RECENT_LOCK = Lock()
DEDUP_SECONDS = 90
LOGIN_ATTEMPTS = {}
LOGIN_LOCK = Lock()
MAX_LOGIN_ATTEMPTS = 5
LOGIN_WINDOW_SECONDS = 300
TRACK_ATTEMPTS = {}
TRACK_LOCK = Lock()
MAX_TRACK_ATTEMPTS = 8
TRACK_WINDOW_SECONDS = 300
FORM_SUBMIT_LOCK = Lock()
FORM_FP_DAY_ATTEMPTS = {}
MAX_FORM_SUBMITS_PER_FP_DAY = 40
FORM_FP_DAY_WINDOW_SECONDS = 86400
# Days 20–25: end-of-cycle batching window (more open).
BATCH_FORM_SUBMITS_PER_FP_DAY = 80
FORM_BATCH_WINDOW_START_DAY = 20
FORM_BATCH_WINDOW_END_DAY = 25
LOOKUP_ATTEMPTS = {}
LOOKUP_LOCK = Lock()
LOOKUP_FP_ATTEMPTS = {}
# Shared office Wi‑Fi: many people type fingerprints in a short window.
MAX_LOOKUPS_PER_IP = 40
LOOKUP_WINDOW_SECONDS = 300
MAX_LOOKUPS_PER_FP = 100
LOOKUP_FP_WINDOW_SECONDS = 3600
LOOKUP_HIT_ATTEMPTS = {}
# Successful name reveals per IP per day (office shared IP needs headroom).
MAX_LOOKUP_HITS_PER_IP = 120
BATCH_LOOKUP_HITS_PER_IP = 250
LOOKUP_HIT_WINDOW_SECONDS = 86400
LOOKUP_TICKET_SECONDS = 3600
LOOKUP_MIN_MS = 0.12
TRACK_LIMIT = 30
MAX_NOTES_CHARS = 200
MAX_FINGERPRINT_LEN = 10
MAX_REQUEST_FUTURE_DAYS = 45
MAX_REQUEST_PAST_DAYS = 60
MIN_FORM_FILL_SECONDS = 2
LOGIN_AUDIT_PATH = BASE_DIR / "data" / "login_audit.log"
LOGIN_AUDIT_LOCK = Lock()
HR_PASSWORD_HASH_PATH = BASE_DIR / "data" / "hr_password.hash"
SHEET_SCRIPT_VERSION = "beform-2026-09-27b"
TURNSTILE_VERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
TURNSTILE_PASS_SECONDS = 20 * 60
DATE_SPAN_LIMITS = {
    "work_remotely": 5,
    "business_mission": 7,
    "sick_leave": 14,
    "unpaid_leave": 14,
    "annual_vacation": 30,
    "sickness_vacation": 30,
    "personal_excuse": 1,
}
FORM_META_CACHE = {"at": 0, "directory": [], "holidays": {}}
FORM_META_SECONDS = 60
SHEET_SYNC_LOCK = Lock()


def invalidate_form_meta() -> None:
    FORM_META_CACHE["at"] = 0


def today_values():
    now = datetime.now()
    return {
        "today": now.strftime("%Y-%m-%d"),
        "today_display": now.strftime("%A, %B %d, %Y"),
        "today_is_saturday": now.weekday() == 5,
    }


def leave_groups_for_form() -> list:
    if not today_values()["today_is_saturday"]:
        return LEAVE_GROUPS
    saturday_options = []
    for group in LEAVE_GROUPS:
        for option in group["options"]:
            if option["value"] == "monthly_saturday":
                saturday_options.append(option)
    if not saturday_options:
        return []
    return [
        {
            "title": "Work",
            "title_ar": "العمل",
            "options": saturday_options,
        }
    ]


def shift_month(year: int, month: int, delta: int) -> tuple[int, int]:
    month += delta
    year += (month - 1) // 12
    month = (month - 1) % 12 + 1
    return year, month


def cycle_start_for(day) -> datetime:
    if day.day >= 26:
        return datetime(day.year, day.month, 26)
    year, month = shift_month(day.year, day.month, -1)
    return datetime(year, month, 26)


def cycle_end_for(start: datetime) -> datetime:
    year, month = shift_month(start.year, start.month, 1)
    return datetime(year, month, 25)


def _parse_request_day(value) -> datetime | None:
    text = str(value or "").strip()[:10]
    if len(text) < 10:
        return None
    try:
        return datetime.strptime(text, "%Y-%m-%d")
    except ValueError:
        return None


def request_is_refund(row: dict) -> bool:
    """Request filed on/after the 1st for a payroll cycle that already closed on the 25th.

    Example: submitted 3 Oct for dates inside 26 Aug–25 Sep (September close) is a refund.
    Submissions before the 1st of the following month stay in the normal tabs.
    """
    submitted = _parse_request_day(row.get("Submitted At"))
    covered = _parse_request_day(row.get("From Date")) or _parse_request_day(row.get("To Date"))
    if not submitted or not covered:
        return False
    cycle_end = cycle_end_for(cycle_start_for(covered))
    year, month = shift_month(cycle_end.year, cycle_end.month, 1)
    refund_from = datetime(year, month, 1)
    return submitted >= refund_from


def payroll_cycles(count: int = 8) -> list:
    start = cycle_start_for(datetime.now())
    cycles = []
    for _ in range(count):
        end = cycle_end_for(start)
        cycles.append({
            "value": start.strftime("%Y-%m-%d"),
            "label": f"{start.strftime('%d %b')} – {end.strftime('%d %b %Y')}",
            "start": start.strftime("%Y-%m-%d"),
            "end": end.strftime("%Y-%m-%d"),
        })
        year, month = shift_month(start.year, start.month, -1)
        start = datetime(year, month, 26)
    return cycles


def row_matches_date_range(row: dict, date_from: str, date_to: str) -> bool:
    submitted = str(row.get("Submitted At") or "")[:10]
    start = str(row.get("From Date") or "")[:10] or submitted
    end = str(row.get("To Date") or "")[:10] or start
    if date_from and end and end < date_from:
        return False
    if date_to and start and start > date_to:
        return False
    return True


def current_cycle_value() -> str:
    return cycle_start_for(datetime.now()).strftime("%Y-%m-%d")


def report_payroll_cycle_start(report: dict) -> str:
    date_text = str(report.get("to_date") or report.get("from_date") or "")[:10]
    try:
        day = datetime.strptime(date_text, "%Y-%m-%d")
    except ValueError:
        return current_cycle_value()
    return cycle_start_for(day).strftime("%Y-%m-%d")


def parse_day_amount(value) -> float:
    text = str(value or "").strip().replace(",", ".")
    if not text:
        return 0.0
    try:
        amount = float(text)
    except ValueError:
        raise ValueError("Day amounts must be numbers such as 0, 0.25, 0.5, or 1.")
    if amount < 0:
        raise ValueError("Day amounts cannot be negative.")
    if amount > 31:
        raise ValueError("Day amounts cannot be more than 31.")
    return round(amount, 2)


def parse_money_amount(value) -> float:
    text = str(value or "").strip().replace(",", "")
    if not text:
        return 0.0
    try:
        amount = float(text)
    except ValueError:
        raise ValueError("Money amounts must be numbers.")
    if amount < 0:
        raise ValueError("Money amounts cannot be negative.")
    if amount > 1_000_000:
        raise ValueError("Money amounts cannot be more than 1,000,000.")
    return round(amount, 2)


KPI_DEPARTMENTS = {"web", "social", "social media", "seo & google", "seo", "google"}
KPI_SCORE_MAX = 5
KPI_FULL_PAYOUT_AT = 90
# Backfill Social KPI scores onto these payroll cycles (26th→25th), then use monthly entry.
KPI_HISTORY_BULK_VALUE = "history-bulk"
KPI_HISTORY_BULK_CYCLES = (
    "2025-12-26",
    "2026-01-26",
    "2026-02-26",
    "2026-03-26",
    "2026-04-26",
    "2026-05-26",
    "2026-06-26",
    "2026-07-26",
    "2026-08-26",
)
KPI_HISTORY_BULK_DEPARTMENTS = {"social", "social media"}
KPI_HISTORY_BULK_LABEL = "مجمعة · 26 Dec 2025 – 25 Sep 2026 (9 months)"


def _kpi_criteria_list(items: list) -> list:
    """Map (en, ar, weight) onto stored score columns, in order. Weights must sum to 1."""
    criteria = []
    for key, (en, ar, weight) in zip(user_store.KPI_CRITERIA_KEYS, items):
        criteria.append({
            "key": key,
            "en": en,
            "ar": ar,
            "weight": float(weight),
        })
    return criteria


def _equal_weight_web(labels: list) -> list:
    weight = round(1 / len(labels), 4)
    # Keep sum exactly 1 by adjusting the last weight.
    items = [(en, ar, weight) for en, ar in labels[:-1]]
    used = weight * (len(labels) - 1)
    items.append((labels[-1][0], labels[-1][1], round(1 - used, 4)))
    return _kpi_criteria_list(items)


# Same rubric for every Content Writer level. Weights sum to 1.
_CONTENT_WRITER_KPI = [
    ("Productivity", "عدد المقالات المنجزة، وحجم العمل، وتحقيق التارجت الشهري", 0.25),
    ("Content Quality", "جودة اللغة، وسلامة المعلومات، ووضوح المحتوى، والأصالة، وترابط الأفكار", 0.25),
    ("SEO Compliance", "توزيع الكلمات المفتاحية، واستخدام H1 و H2 و H3، وتطبيق قواعد SEO، وتحقيق Search Intent", 0.20),
    ("Time Management", "الالتزام بمواعيد التسليم، وإنجاز المهام في الوقت المحدد، وسرعة التعامل مع التعديلات", 0.15),
    ("Research & Creativity", "دقة البحث، وتحليل المنافسين، وتقديم أفكار مميزة، والقدرة على كتابة محتوى غير تقليدي", 0.10),
    ("Development & Collaboration", "الاستفادة من الملاحظات، وتطور مستوى الكتابة، والتعاون مع الفريق، والاستجابة للتوجيهات", 0.05),
]


# Keyed by job role; "" is the original general set (legacy equal-weight web criteria).
KPI_CRITERIA = _equal_weight_web([
    ("Attendance time", "مواعيد الحضور"),
    ("Working hours", "الالتزام بساعات العمل"),
    ("Delivery deadlines", "الالتزام بمواعيد التسليم"),
    ("Delivery quality", "جودة التسليم"),
    ("Problem handling speed", "سرعة التعامل مع المشاكل"),
])
KPI_CRITERIA_SETS = {
    "Front End": _equal_weight_web([
        ("Code Quality", "جودة الكود"),
        ("Page Delivery Speed", "سرعة تسليم الصفحات"),
        ("Front-End Performance", "أداء الواجهة"),
        ("Responsive & Cross-Browser", "التوافق مع الشاشات والمتصفحات"),
        ("Bug-Free Delivery", "تسليم بدون أخطاء"),
    ]),
    "Back End": _equal_weight_web([
        ("Code Quality", "جودة الكود"),
        ("Feature Delivery Speed", "سرعة تسليم الخصائص"),
        ("System Performance", "أداء النظام"),
        ("DB Structure & Efficiency", "هيكلة قاعدة البيانات وكفاءتها"),
        ("Security Practices", "ممارسات الأمان"),
    ]),
    "Account Manager": _equal_weight_web([
        ("Requirement Accuracy", "دقة المتطلبات"),
        ("Task Clarity for Dev Team", "وضوح المهام لفريق التطوير"),
        ("Change Management", "إدارة التغييرات"),
        ("Milestone Delivery Control", "متابعة تسليم المراحل"),
        ("Communication Efficiency", "كفاءة التواصل"),
    ]),
    "Performance · Team Leader": _kpi_criteria_list([
        ("Leadership, Team Management & Development", "قيادة الفريق وإدارته وتطويره", 0.25),
        ("Strategic Campaign Planning", "التخطيط الاستراتيجي للحملات", 0.20),
        ("Achieving Overall KPIs (ROI)", "تحقيق مؤشرات الأداء الكلية (ROI)", 0.20),
        ("Team-wide Renewal Rate for the Period", "معدل التجديد على مستوى الفريق", 0.25),
        ("Commitment & Discipline", "الالتزام والانضباط", 0.10),
    ]),
    "Performance · Senior": _kpi_criteria_list([
        ("Campaign Execution & Management", "تنفيذ وإدارة الحملات", 0.20),
        ("Campaign KPI Achievement (CPA / CTR / CPC / ROAS)", "تحقيق مؤشرات الحملة", 0.25),
        ("Data Analysis & Data-Driven Decision Making", "تحليل البيانات واتخاذ القرار", 0.10),
        ("Technical Platform Knowledge (Meta, TikTok, Snapchat, LinkedIn, X)", "المعرفة التقنية بالمنصات", 0.15),
        ("Renewal Rate for the Period", "معدل التجديد للفترة", 0.25),
        ("Communication & Commitment", "التواصل والالتزام", 0.05),
    ]),
    "Performance · Mid-Level": _kpi_criteria_list([
        ("Independent Campaign Execution", "تنفيذ الحملات باستقلالية", 0.20),
        ("Achieving Assigned KPIs", "تحقيق المؤشرات المطلوبة", 0.20),
        ("Basic Data Analysis", "تحليل البيانات الأساسي", 0.15),
        ("Platform & Tool Knowledge", "معرفة المنصات والأدوات", 0.15),
        ("Renewal Rate for the Period", "معدل التجديد للفترة", 0.25),
        ("Team Communication", "التواصل مع الفريق", 0.05),
    ]),
    "Performance · Junior": _kpi_criteria_list([
        ("Execution of Assigned Tasks", "تنفيذ المهام المطلوبة", 0.30),
        ("Learning Curve & Growth", "منحنى التعلم والنمو", 0.15),
        ("Adherence to Core KPIs", "الالتزام بالمؤشرات الأساسية", 0.15),
        ("Platform Knowledge (Basics)", "معرفة أساسيات المنصات", 0.15),
        ("Renewal Rate for the Period", "معدل التجديد للفترة", 0.25),
    ]),
    "Creative AI · Team Leader": _kpi_criteria_list([
        ("Team Leadership & Management", "قيادة وإدارة الفريق", 0.25),
        ("Creative Direction & Brand Consistency Across the Team", "التوجيه الإبداعي واتساق الهوية", 0.20),
        ("Overall Project Deadline Adherence", "الالتزام بمواعيد المشاريع", 0.20),
        ("Team Member Development & Training", "تطوير وتدريب أعضاء الفريق", 0.15),
        ("Reporting & Communication with Management/Clients", "التقارير والتواصل مع الإدارة/العملاء", 0.10),
        ("Improving Creative Processes", "تحسين العمليات الإبداعية", 0.10),
    ]),
    "Creative AI · Member": _kpi_criteria_list([
        ("Design & Video Quality and Creativity", "جودة وإبداع التصميم والفيديو", 0.30),
        ("Brand Consistency", "اتساق الهوية البصرية", 0.20),
        ("On-Time Delivery & Turnaround Speed", "السرعة والالتزام بمواعيد التسليم", 0.20),
        ("Technical Skill (AI Tools + Prompting)", "المهارة التقنية (أدوات AI والـ Prompting)", 0.15),
        ("Communication", "التواصل", 0.15),
    ]),
    "Growth · Team Leader": _kpi_criteria_list([
        ("Relationship Leadership & Issue Management", "قيادة العلاقات وإدارة المشكلات", 0.25),
        ("Team Management & Development", "إدارة الفريق وتطويره", 0.20),
        ("Retention & Renewal KPIs", "مؤشرات الاحتفاظ والتجديد", 0.25),
        ("Reporting & Management Communication", "التقارير والتواصل مع الإدارة", 0.15),
        ("Commitment & Discipline", "الالتزام والانضباط", 0.15),
    ]),
    "Growth · Senior": _kpi_criteria_list([
        ("Daily Task Execution (Follow-ups, Reports)", "تنفيذ المهام اليومية", 0.25),
        ("Retention & Renewal KPIs", "مؤشرات الاحتفاظ والتجديد", 0.25),
        ("Client & Management Communication and Reporting", "التواصل والتقارير مع العميل/الإدارة", 0.20),
        ("Problem Solving & Issue Management", "حل المشكلات وإدارتها", 0.15),
        ("Commitment & Discipline", "الالتزام والانضباط", 0.15),
    ]),
    "Growth · Mid-Level": _kpi_criteria_list([
        ("Daily Task Execution (Follow-ups, Reports)", "تنفيذ المهام اليومية", 0.25),
        ("Retention & Renewal KPIs", "مؤشرات الاحتفاظ والتجديد", 0.25),
        ("Client & Management Communication and Reporting", "التواصل والتقارير مع العميل/الإدارة", 0.20),
        ("Problem Solving & Issue Management", "حل المشكلات وإدارتها", 0.15),
        ("Commitment & Discipline", "الالتزام والانضباط", 0.15),
    ]),
    "Growth · Junior": _kpi_criteria_list([
        ("Daily Task Execution (Follow-ups, Reports)", "تنفيذ المهام اليومية", 0.25),
        ("Learning Curve & Growth", "منحنى التعلم والنمو", 0.20),
        ("Retention & Renewal KPIs", "مؤشرات الاحتفاظ والتجديد", 0.25),
        ("Commitment & Discipline", "الالتزام والانضباط", 0.15),
        ("Knowledge of Work Tools (CRM / Reporting)", "معرفة أدوات العمل", 0.15),
    ]),
    "Google · Team Leader": _kpi_criteria_list([
        ("Leadership, Team Management & Development", "قيادة وإدارة وتطوير الفريق", 0.20),
        ("Account Strategy & Media Planning", "استراتيجية الحسابات وتخطيط الميديا", 0.15),
        ("Team-wide Performance KPIs (ROAS / CPA / Conversions)", "مؤشرات أداء الفريق ككل", 0.25),
        ("Team-wide Renewal Rate for the Period", "نسبة تجديد عملاء الفريق في الفترة", 0.20),
        ("Budget Pacing, Policy & Account Health (MCC)", "إدارة الميزانيات وسلامة الحسابات", 0.10),
        ("Commitment & Discipline", "الالتزام والانضباط", 0.10),
    ]),
    "Google · Senior": _kpi_criteria_list([
        ("Campaign Execution & Management (Search / PMax / Shopping / Display / YouTube)", "تنفيذ وإدارة الحملات", 0.15),
        ("Campaign KPI Achievement (CPA / ROAS / CTR / Conv. Rate)", "تحقيق مؤشرات أداء الحملات", 0.25),
        ("Conversion Tracking & Measurement (GA4 / GTM / Enhanced Conversions)", "تتبع التحويلات والقياس", 0.10),
        ("Data Analysis & Data-Driven Decisions", "تحليل البيانات واتخاذ القرار", 0.10),
        ("Renewal Rate for the Period", "نسبة التجديد في الفترة", 0.25),
        ("Budget Pacing & Account Health", "إدارة الميزانية وسلامة الحساب", 0.10),
        ("Communication & Mentoring", "التواصل وتوجيه الفريق", 0.05),
    ]),
    "Google · Mid-Level": _kpi_criteria_list([
        ("Independent Campaign Execution", "تنفيذ الحملات باستقلالية", 0.20),
        ("Achieving Assigned KPIs", "تحقيق المؤشرات المسندة", 0.20),
        ("Search Terms & Negatives Management", "إدارة الكلمات والـ Search Terms والـ Negatives", 0.10),
        ("Ad Copy & Assets Quality", "جودة الإعلانات والـ Assets", 0.10),
        ("Tracking & Basic Analysis", "التتبع والتحليل الأساسي", 0.10),
        ("Renewal Rate for the Period", "نسبة التجديد في الفترة", 0.25),
        ("Team Communication", "التواصل مع الفريق", 0.05),
    ]),
    "Google · Junior": _kpi_criteria_list([
        ("Execution of Assigned Tasks", "إنجاز المهام المسندة", 0.30),
        ("Learning Curve & Growth", "منحنى التعلم والتطور", 0.15),
        ("Adherence to Core KPIs & Budget Pacing", "الالتزام بالمؤشرات الأساسية والميزانية", 0.15),
        ("Google Ads Platform Knowledge (Basics) & Certifications", "معرفة منصة جوجل ادز والشهادات", 0.15),
        ("Renewal Rate for the Period", "نسبة التجديد في الفترة", 0.25),
    ]),
    "Google · Trainee": _kpi_criteria_list([
        ("Task Completion & Accuracy", "إنجاز المهام ودقتها", 0.30),
        ("Learning Speed & Certifications Progress", "سرعة التعلم والتقدم في الشهادات", 0.30),
        ("Google Ads Fundamentals Understanding", "فهم أساسيات جوجل ادز", 0.20),
        ("Attendance, Commitment & Attitude", "الحضور والالتزام والسلوك", 0.20),
    ]),
    "SEO · Team Leader": _kpi_criteria_list([
        ("Leadership, Team Management & Development", "القيادة وإدارة وتطوير الفريق", 0.20),
        ("SEO Strategy & Client Planning", "استراتيجية السيو وتخطيط العملاء", 0.15),
        ("Team-wide SEO KPIs (Traffic / Rankings / Leads)", "مؤشرات أداء الفريق ككل", 0.20),
        ("Team-wide Renewal Rate for the Period", "نسبة تجديد عملاء الفريق في الفترة", 0.25),
        ("Quality Control & Client Reporting", "مراجعة الجودة وتقارير العملاء", 0.10),
        ("Commitment & Discipline", "الالتزام والانضباط", 0.10),
    ]),
    "SEO · Senior": _kpi_criteria_list([
        ("Technical SEO Audits & Implementation", "الأوديت التقني والتنفيذ", 0.20),
        ("Client SEO KPIs Achievement (Organic Traffic / Rankings / Conversions)", "تحقيق مؤشرات السيو لعملائه", 0.25),
        ("Content & On-Page Strategy", "استراتيجية المحتوى والـ On-Page", 0.10),
        ("Data Analysis & Reporting (GSC / GA4)", "تحليل البيانات والتقارير", 0.10),
        ("Renewal Rate for the Period", "نسبة التجديد في الفترة", 0.20),
        ("Mentoring Juniors & Communication", "توجيه الجونيورز والتواصل", 0.15),
    ]),
    "SEO · Mid-Level": _kpi_criteria_list([
        ("Independent Execution of SEO Plans", "تنفيذ خطط السيو باستقلالية", 0.20),
        ("Achieving Assigned Client KPIs", "تحقيق مؤشرات العملاء المسندة", 0.20),
        ("Keyword Research & On-Page Optimization", "بحث الكلمات وتحسين الصفحات", 0.15),
        ("Link Building & Off-Page Quality", "بناء الروابط وجودة الـ Off-Page", 0.10),
        ("Renewal Rate for the Period", "نسبة التجديد في الفترة", 0.25),
        ("Reporting & Team Communication", "التقارير والتواصل مع الفريق", 0.10),
    ]),
    "SEO · Specialist": _kpi_criteria_list([
        ("Technical SEO Audits & Implementation", "الأوديت التقني والتنفيذ", 0.20),
        ("Keyword Research & On-Page Optimization", "بحث الكلمات وتحسين الصفحات", 0.20),
        ("Organic SEO KPIs Achievement", "تحقيق مؤشرات السيو العضوي", 0.20),
        ("Backlink Analysis & Quality Link Building", "تحليل الباك لينكس وبناء روابط عالية الجودة", 0.15),
        ("Data Analysis & Reporting", "تحليل البيانات والتقارير", 0.10),
        ("Ownership, Communication & Delivery", "الملكية والتواصل والتسليم", 0.15),
    ]),
    "SEO · Junior": _kpi_criteria_list([
        ("Execution of Assigned Tasks", "تنفيذ المهام المسندة", 0.30),
        ("Learning Curve & Growth", "منحنى التعلم والتطور", 0.15),
        ("SEO Tools Proficiency", "إتقان أدوات السيو", 0.15),
        ("On-Page & Content Optimization Basics", "أساسيات الـ On-Page وتحسين المحتوى", 0.15),
        ("Renewal Rate for the Period", "نسبة التجديد في الفترة", 0.25),
    ]),
    "SEO · Trainee": _kpi_criteria_list([
        ("Task Completion & Accuracy", "إنجاز المهام ودقتها", 0.30),
        ("Learning Speed & Training Progress", "سرعة التعلم والتقدم في خطة التدريب", 0.30),
        ("SEO Fundamentals Understanding", "فهم أساسيات السيو", 0.20),
        ("Attendance, Commitment & Attitude", "الحضور والالتزام والسلوك", 0.20),
    ]),
    "Content Writer · Team Leader": _kpi_criteria_list(_CONTENT_WRITER_KPI),
    "Content Writer · Senior": _kpi_criteria_list(_CONTENT_WRITER_KPI),
    "Content Writer · Mid-Level": _kpi_criteria_list(_CONTENT_WRITER_KPI),
    "Content Writer · Junior": _kpi_criteria_list(_CONTENT_WRITER_KPI),
    "Content Writer · Trainee": _kpi_criteria_list(_CONTENT_WRITER_KPI),
    "WordPress · Team Leader": _kpi_criteria_list([
        ("Leadership, Team Management & Development", "القيادة وإدارة وتطوير الفريق", 0.20),
        ("WordPress Delivery Standards & Planning", "معايير التسليم وتخطيط مشاريع ووردبريس", 0.15),
        ("Team-wide Delivery & Quality KPIs", "مؤشرات أداء الفريق في التسليم والجودة", 0.20),
        ("Team-wide Renewal Rate for the Period", "نسبة تجديد عملاء الفريق في الفترة", 0.25),
        ("Quality Control & Client Reporting", "مراجعة الجودة وتقارير العملاء", 0.10),
        ("Commitment & Discipline", "الالتزام والانضباط", 0.10),
    ]),
    "WordPress · Senior": _kpi_criteria_list([
        ("Complex WordPress Builds & Customization", "بناء وتخصيص مواقع ووردبريس المتقدمة", 0.25),
        ("SEO Implementation on WordPress", "تنفيذ السيو على ووردبريس", 0.15),
        ("Speed, Security & Maintenance", "السرعة والأمان والصيانة", 0.15),
        ("Renewal Rate for the Period", "نسبة التجديد في الفترة", 0.20),
        ("Mentoring Juniors & Communication", "توجيه الجونيورز والتواصل", 0.15),
        ("Client Reporting & Handover Quality", "تقارير العملاء وجودة التسليم", 0.10),
    ]),
    "WordPress · Mid-Level": _kpi_criteria_list([
        ("Independent WordPress Site Delivery", "تسليم مواقع ووردبريس باستقلالية", 0.25),
        ("Theme/Plugin Setup & Customization", "إعداد القوالب والإضافات والتخصيص", 0.20),
        ("On-Page SEO & Performance Basics", "أساسيات السيو وأداء الموقع", 0.15),
        ("Renewal Rate for the Period", "نسبة التجديد في الفترة", 0.25),
        ("Reporting & Team Communication", "التقارير والتواصل مع الفريق", 0.15),
    ]),
    "WordPress · Junior": _kpi_criteria_list([
        ("Execution of Assigned WordPress Tasks", "تنفيذ مهام ووردبريس المسندة", 0.30),
        ("Learning Curve & Growth", "منحنى التعلم والتطور", 0.15),
        ("WordPress Tools & CMS Proficiency", "إتقان أدوات ووردبريس", 0.15),
        ("Content & Page Building Basics", "أساسيات بناء الصفحات والمحتوى", 0.15),
        ("Renewal Rate for the Period", "نسبة التجديد في الفترة", 0.25),
    ]),
    "WordPress · Trainee": _kpi_criteria_list([
        ("Task Completion & Accuracy", "إنجاز المهام ودقتها", 0.30),
        ("Learning Speed & Training Progress", "سرعة التعلم والتقدم في خطة التدريب", 0.30),
        ("WordPress Fundamentals Understanding", "فهم أساسيات ووردبريس", 0.20),
        ("Attendance, Commitment & Attitude", "الحضور والالتزام والسلوك", 0.20),
    ]),
    "Account Manager · Team Leader": _kpi_criteria_list([
        ("Leadership, Team Management & Development", "القيادة وإدارة وتطوير الفريق", 0.20),
        ("Account Strategy & Client Planning", "استراتيجية الحسابات وتخطيط العملاء", 0.15),
        ("Team-wide Client Satisfaction KPIs", "مؤشرات رضا عملاء الفريق", 0.20),
        ("Team-wide Renewal Rate for the Period", "نسبة تجديد عملاء الفريق في الفترة", 0.25),
        ("Quality Control & Reporting Standards", "مراجعة الجودة ومعايير التقارير", 0.10),
        ("Commitment & Discipline", "الالتزام والانضباط", 0.10),
    ]),
    "Account Manager · Senior": _kpi_criteria_list([
        ("Requirement Accuracy & Scoping", "دقة المتطلبات وتحديد النطاق", 0.20),
        ("Client Communication & Follow-up", "التواصل مع العملاء والمتابعة", 0.20),
        ("Plan Clarity for Delivery Teams", "وضوح الخطة لفرق التنفيذ", 0.15),
        ("Renewal Rate for the Period", "نسبة التجديد في الفترة", 0.25),
        ("Mentoring Juniors & Escalation Handling", "توجيه الجونيورز وإدارة التصعيد", 0.20),
    ]),
    "Account Manager · Mid-Level": _kpi_criteria_list([
        ("Independent Account Handling", "إدارة الحسابات باستقلالية", 0.20),
        ("Requirement Gathering & Task Briefs", "جمع المتطلبات وكتابة المهام", 0.20),
        ("Client Follow-up & Status Updates", "متابعة العملاء وتحديث الحالة", 0.15),
        ("Renewal Rate for the Period", "نسبة التجديد في الفترة", 0.25),
        ("Reporting & Team Coordination", "التقارير والتنسيق مع الفريق", 0.20),
    ]),
    "Account Manager · Junior": _kpi_criteria_list([
        ("Execution of Assigned Account Tasks", "تنفيذ مهام الحسابات المسندة", 0.30),
        ("Learning Curve & Growth", "منحنى التعلم والتطور", 0.15),
        ("Client Communication Basics", "أساسيات التواصل مع العملاء", 0.15),
        ("Brief Accuracy & Follow-up", "دقة البريف والمتابعة", 0.15),
        ("Renewal Rate for the Period", "نسبة التجديد في الفترة", 0.25),
    ]),
    "Account Manager · Trainee": _kpi_criteria_list([
        ("Task Completion & Accuracy", "إنجاز المهام ودقتها", 0.30),
        ("Learning Speed & Training Progress", "سرعة التعلم والتقدم في خطة التدريب", 0.30),
        ("Account Management Fundamentals", "فهم أساسيات إدارة الحسابات", 0.20),
        ("Attendance, Commitment & Attitude", "الحضور والالتزام والسلوك", 0.20),
    ]),
    "": KPI_CRITERIA,
}


def kpi_criteria_for(criteria_set: str) -> list:
    return KPI_CRITERIA_SETS.get(criteria_set or "", KPI_CRITERIA)


def kpi_criteria_set_label(criteria_set: str) -> str:
    return criteria_set or "General criteria"


def kpi_enabled_for(department: str) -> bool:
    return " ".join(str(department or "").strip().lower().split()) in KPI_DEPARTMENTS


def can_manage_kpi(manager: dict | None) -> bool:
    if not manager:
        return False
    return is_hr(manager) or kpi_enabled_for(manager.get("department") or "")


def can_propose_employee_changes(manager: dict | None) -> bool:
    return bool(manager and manager_role(manager) == "team" and (manager.get("team") or "").strip())


def can_approve_employee_changes(manager: dict | None) -> bool:
    return bool(manager and is_hr(manager))


def can_approve_kpi(manager: dict | None) -> bool:
    """Department managers and HR approve team-leader submissions."""
    if not manager or not can_manage_kpi(manager):
        return False
    return manager_role(manager) != "team"


def can_score_kpi_person(manager: dict, person: dict) -> bool:
    """Team leaders score their team except Team Leader roles; managers/HR score everyone they can see."""
    if not can_manage_kpi(manager):
        return False
    if manager_role(manager) != "team":
        return True
    role = (person.get("job_role") or person.get("criteria_set") or "").strip()
    return not role.endswith("Team Leader")


def kpi_result(scores: dict, kpi_amount: float, criteria: list | None = None) -> dict:
    """Sheet formula: overall% = sum(score × weight) / 5 × 100. Scores are 1–5; weights sum to 1."""
    criteria = criteria or KPI_CRITERIA
    weighted = 0.0
    for item in criteria:
        score = min(float(KPI_SCORE_MAX), max(0.0, float(scores.get(item["key"]) or 0)))
        weighted += score * float(item.get("weight") or 0)
    total = round(weighted / float(KPI_SCORE_MAX) * 100, 2)
    payout_percent = 100.0 if total >= KPI_FULL_PAYOUT_AT else total
    return {
        "total": total,
        "payout_percent": payout_percent,
        "payout_amount": round(float(kpi_amount or 0) * payout_percent / 100, 2),
        "weighted_sum": round(weighted, 4),
    }


def parse_kpi_score(value) -> float | None:
    text = str(value or "").strip().replace(",", ".").rstrip("%")
    if not text:
        return None
    try:
        score = float(text)
    except ValueError:
        raise ValueError(f"KPI scores must be numbers from 1 to {KPI_SCORE_MAX}.")
    if score < 0 or score > KPI_SCORE_MAX:
        raise ValueError(f"Each KPI score must be from 0 to {KPI_SCORE_MAX}.")
    return round(score, 2)


def parse_kpi_percent(value) -> float | None:
    text = str(value or "").strip().replace(",", ".").rstrip("%")
    if not text:
        return None
    try:
        percent = float(text)
    except ValueError:
        raise ValueError("KPI percent must be a number from 0 to 100.")
    if percent < 0 or percent > 100:
        raise ValueError("KPI percent must be from 0 to 100.")
    return round(percent, 2)


def scores_for_overall_percent(percent: float, criteria: list) -> dict:
    """Build 1–5 criterion scores that reproduce ``percent`` with the sheet formula."""
    score = round(float(percent) / 100.0 * float(KPI_SCORE_MAX), 2)
    scores = {key: 0.0 for key in user_store.KPI_CRITERIA_KEYS}
    for item in criteria:
        scores[item["key"]] = score
    return scores


def social_kpi_history_employees() -> list:
    rows = []
    for employee in user_store.list_employees():
        if not employee.get("active", True):
            continue
        department = employee.get("department") or ""
        if " ".join(department.strip().lower().split()) not in KPI_HISTORY_BULK_DEPARTMENTS:
            continue
        fingerprint = user_store.normalize_fingerprint_id(employee.get("fingerprint"))
        if not fingerprint:
            continue
        job_role = employee.get("job_role") or ""
        rows.append({
            "id": employee.get("id"),
            "name": employee.get("name") or "",
            "department": department,
            "team": employee.get("team") or "",
            "job_role": job_role,
            "device": user_store.normalize_device(employee.get("device") or ""),
            "fingerprint": fingerprint,
            "kpi_amount": float(employee.get("kpi_amount") or 0),
            "needs_role": not bool(job_role and job_role in KPI_CRITERIA_SETS),
        })
    rows.sort(key=lambda item: (item["team"].lower(), item["name"].lower()))
    return rows



def cycle_label_for(cycle_start: str) -> str:
    try:
        start = datetime.strptime(str(cycle_start or "")[:10], "%Y-%m-%d")
    except ValueError:
        return str(cycle_start or "")
    return f"{start.strftime('%d %b')} – {cycle_end_for(start).strftime('%d %b %Y')}"


def kpi_month_label_for(cycle_start: str) -> str:
    """KPI-only display name: calendar month of the payroll cycle's closing day.

    Storage keys stay as payroll cycle starts (26th) so existing evaluations
    keep matching. Example: 2026-09-26 (26 Sep–25 Oct) → "October 2026".
    """
    try:
        start = datetime.strptime(str(cycle_start or "")[:10], "%Y-%m-%d")
    except ValueError:
        return str(cycle_start or "")
    return cycle_end_for(start).strftime("%B %Y")


def kpi_cycles(count: int = 8) -> list:
    """Closed payroll cycles only, with calendar-month labels for the KPI UI.

    The cycle that is still open (today is on or before its 25th) is omitted,
    so the newest month is the one being evaluated. On 6 Dec that is November,
    and December stays hidden until 26 Dec.
    """
    today = datetime.now().date()
    closed = []
    for item in payroll_cycles(count + 1):
        try:
            end = datetime.strptime(item["end"], "%Y-%m-%d").date()
        except ValueError:
            continue
        if end >= today:
            continue
        closed.append({**item, "label": kpi_month_label_for(item["start"])})
    return closed[:count]


def kpi_history_for_employee(employee: dict | None) -> list:
    if not employee or not kpi_enabled_for(employee.get("department") or ""):
        return []
    history = []
    for item in user_store.kpi_evaluations_for_employee(
        employee.get("device") or "",
        employee.get("fingerprint") or "",
        limit=12,
    ):
        if item.get("status") != user_store.KPI_STATUS_APPROVED:
            continue
        criteria = kpi_criteria_for(item["criteria_set"])
        result = kpi_result(item["scores"], item["kpi_amount"], criteria)
        history.append({
            "cycle_label": kpi_month_label_for(item["cycle_start"]),
            "total": result["total"],
            "payout_percent": result["payout_percent"],
            "criteria_set": item["criteria_set"],
            "criteria": [
                {
                    "ar": criterion["ar"],
                    "en": criterion["en"],
                    "score": item["scores"].get(criterion["key"], 0),
                    "weight": criterion.get("weight") or 0,
                }
                for criterion in criteria
            ],
            "max_score": KPI_SCORE_MAX,
            "full_payout_at": KPI_FULL_PAYOUT_AT,
        })
    return history


def attach_payroll_adjustments(report: dict) -> dict:
    cycle_start = report_payroll_cycle_start(report)
    report["cycle_start"] = cycle_start
    report["cycle_label"] = next(
        (item["label"] for item in payroll_cycles() if item["start"] == cycle_start),
        cycle_start,
    )
    return report

def attendance_workbook_bytes(report: dict) -> bytes:
    cycle_start = report_payroll_cycle_start(report)
    adjustments = user_store.payroll_adjustments_map(cycle_start)
    return build_xlsx_workbook(attendance.report_sheets(report, adjustments))


def store_attendance_report(token: str, report: dict) -> None:
    payload = {"at": time.time(), "report": report}
    ATTENDANCE_EXPORTS[token] = payload
    ATTENDANCE_REPORT_DIR.mkdir(parents=True, exist_ok=True)
    path = ATTENDANCE_REPORT_DIR / f"{token}.json"
    path.write_text(json.dumps(payload), encoding="utf-8")


def load_attendance_report(token: str) -> dict | None:
    payload = ATTENDANCE_EXPORTS.get(token or "")
    if payload and payload.get("report"):
        return payload
    path = ATTENDANCE_REPORT_DIR / f"{token}.json"
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None
    if payload.get("report"):
        ATTENDANCE_EXPORTS[token] = payload
    return payload


LEAVE_GROUPS = [
    {
        "title": "Work",
        "title_ar": "العمل",
        "options": [
            {"value": "work_remotely", "en": "Work Remotely", "ar": "عمل عن بعد"},
            {"value": "monthly_saturday", "en": "Monthly Saturday Work", "ar": "عمل السبت الشهري"},
        ],
    },
    {
        "title": "Leaves",
        "title_ar": "الإجازات",
        "options": [
            {"value": "business_mission", "en": "Business Mission", "ar": "مهمة عمل"},
            {"value": "sick_leave", "en": "Sick Leave", "ar": "إجازة مرضية"},
            {"value": "personal_excuse", "en": "Personal Excuse", "ar": "إذن تأخير"},
            {"value": "unpaid_leave", "en": "Unpaid Leave", "ar": "إجازة بدون راتب"},
            {"value": "missing_punch_in", "en": "Missing Punch In", "ar": "نسيان بصمة حضور"},
            {"value": "missing_punch_out", "en": "Missing Punch Out", "ar": "نسيان بصمة انصراف"},
        ],
    },
    {
        "title": "Vacations",
        "title_ar": "الإجازات السنوية / المرضية",
        "options": [
            {"value": "annual_vacation", "en": "Annual Vacation", "ar": "إجازة سنوية"},
            {"value": "sickness_vacation", "en": "Sickness Vacation", "ar": "إجازة مرضية طويلة"},
        ],
    },
]

PUNCH_TYPES = {"missing_punch_in", "missing_punch_out"}
TIME_RANGE_TYPES = {"business_mission", "personal_excuse"}
DATE_RANGE_TYPES = {"sick_leave", "unpaid_leave", "annual_vacation", "sickness_vacation", "work_remotely"}
SATURDAY_TYPES = {"monthly_saturday"}
SINGLE_DATE_TYPES = SATURDAY_TYPES | PUNCH_TYPES
SALES_BLOCKED_REQUEST_TYPES = SATURDAY_TYPES | {"missing_punch_out"}

def all_departments(active_only: bool = True) -> list:
    return [
        {"value": dept["value"], "label": dept["label"]}
        for dept in user_store.list_custom_departments(active_only=active_only)
    ]


def department_maps():
    departments = all_departments(active_only=True)
    return {
        "items": departments,
        "values": {item["value"] for item in departments},
        "labels": {item["value"]: item["label"] for item in departments},
        "label_set": {item["label"] for item in departments},
    }


def get_hr_password_secret() -> str:
    """Return a werkzeug password hash for the env HR account (never plaintext compare)."""
    load_dotenv(BASE_DIR / ".env", override=True)
    for candidate in (
        (os.getenv("MANAGER_HR_PASSWORD_HASH") or "").strip(),
        (os.getenv("MANAGER_HR_PASSWORD") or "").strip(),
    ):
        if candidate.startswith(("pbkdf2:", "scrypt:", "argon2:")):
            return candidate
    try:
        if HR_PASSWORD_HASH_PATH.exists():
            stored = HR_PASSWORD_HASH_PATH.read_text(encoding="utf-8").strip()
            if stored.startswith(("pbkdf2:", "scrypt:", "argon2:")):
                return stored
    except OSError:
        pass
    plain = (os.getenv("MANAGER_HR_PASSWORD") or "").strip()
    if not plain:
        return ""
    hashed = generate_password_hash(plain)
    try:
        HR_PASSWORD_HASH_PATH.parent.mkdir(parents=True, exist_ok=True)
        HR_PASSWORD_HASH_PATH.write_text(hashed, encoding="utf-8")
    except OSError:
        pass
    return hashed


def get_managers():
    secret = get_hr_password_secret()
    if not secret:
        return {}
    return {
        "hr": {
            "name": "HR Manager",
            "department": "ALL",
            "role": "hr",
            "team": "",
            "password": secret,
        },
    }


def option_lookup():
    mapping = {}
    for group in LEAVE_GROUPS:
        for option in group["options"]:
            mapping[option["value"]] = option
    return mapping


def webhook_url():
    return os.getenv("GOOGLE_SHEET_WEBHOOK", "").strip() or GOOGLE_SHEET_WEBHOOK


def sheet_secret():
    return os.getenv("SHEET_SECRET", "").strip()


def password_matches(stored: str, provided: str) -> bool:
    if not stored or not provided:
        return False
    if stored.startswith(("pbkdf2:", "scrypt:", "argon2:")):
        return check_password_hash(stored, provided)
    # Plaintext passwords are no longer accepted.
    return False


def get_csrf_token() -> str:
    token = session.get("csrf_token")
    if not token:
        token = secrets.token_hex(32)
        session["csrf_token"] = token
    return token


def csrf_is_valid() -> bool:
    sent = request.form.get("csrf_token", "") or request.headers.get("X-CSRF-Token", "")
    if not sent and request.is_json:
        sent = str((request.get_json(silent=True) or {}).get("csrf_token") or "")
    expected = session.get("csrf_token", "")
    return bool(sent) and bool(expected) and hmac.compare_digest(sent, expected)


def client_ip() -> str:
    return request.remote_addr or "unknown"


def parse_fingerprint_id(value) -> str | None:
    text = str(value or "").strip()
    if not text.isdigit():
        return None
    if not (1 <= len(text) <= MAX_FINGERPRINT_LEN):
        return None
    return text


def ensure_lookup_ticket() -> str:
    ticket = session.get("lookup_ticket")
    at = session.get("lookup_ticket_at")
    try:
        fresh = bool(ticket and at and (time.time() - float(at)) < LOOKUP_TICKET_SECONDS)
    except (TypeError, ValueError):
        fresh = False
    if fresh:
        return str(ticket)
    ticket = secrets.token_hex(16)
    session["lookup_ticket"] = ticket
    session["lookup_ticket_at"] = time.time()
    return ticket


def lookup_ticket_is_valid(sent: str) -> bool:
    expected = session.get("lookup_ticket")
    at = session.get("lookup_ticket_at")
    if not expected or not at or not sent:
        return False
    try:
        if (time.time() - float(at)) > LOOKUP_TICKET_SECONDS:
            return False
    except (TypeError, ValueError):
        return False
    return hmac.compare_digest(str(sent), str(expected))


def lookup_fingerprint_is_limited(fingerprint: str) -> bool:
    return _rate_limited(
        LOOKUP_FP_ATTEMPTS,
        LOOKUP_LOCK,
        f"{client_ip()}|{normalize_fingerprint(fingerprint)}",
        MAX_LOOKUPS_PER_FP,
        LOOKUP_FP_WINDOW_SECONDS,
    )


def lookup_hits_are_limited(ip: str) -> bool:
    max_hits = BATCH_LOOKUP_HITS_PER_IP if in_form_batch_window() else MAX_LOOKUP_HITS_PER_IP
    return _rate_limited(
        LOOKUP_HIT_ATTEMPTS,
        LOOKUP_LOCK,
        ip or "unknown",
        max_hits,
        LOOKUP_HIT_WINDOW_SECONDS,
    )


def lookup_session_is_ready() -> bool:
    """Lookup only after the visitor loaded a real form/track page recently."""
    opened = session.get("form_opened_at")
    if not opened:
        return False
    try:
        return (time.time() - float(opened)) < LOOKUP_TICKET_SECONDS
    except (TypeError, ValueError):
        return False


def write_login_audit(*, username: str, success: bool, reason: str = "") -> None:
    payload = {
        "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "ip": client_ip(),
        "username": (username or "").strip().lower()[:80],
        "success": bool(success),
        "reason": (reason or "")[:120],
        "ua": (request.headers.get("User-Agent") or "")[:180],
    }
    line = json.dumps(payload, ensure_ascii=True) + "\n"
    try:
        LOGIN_AUDIT_PATH.parent.mkdir(parents=True, exist_ok=True)
        with LOGIN_AUDIT_LOCK:
            with LOGIN_AUDIT_PATH.open("a", encoding="utf-8") as handle:
                handle.write(line)
    except OSError:
        pass


def login_is_locked(ip: str) -> bool:
    now = time.time()
    with LOGIN_LOCK:
        record = LOGIN_ATTEMPTS.get(ip)
        if not record:
            return False
        if now - record["start"] > LOGIN_WINDOW_SECONDS:
            LOGIN_ATTEMPTS.pop(ip, None)
            return False
        return record["count"] >= MAX_LOGIN_ATTEMPTS


def record_login_failure(ip: str) -> None:
    now = time.time()
    with LOGIN_LOCK:
        record = LOGIN_ATTEMPTS.get(ip)
        if not record or now - record["start"] > LOGIN_WINDOW_SECONDS:
            LOGIN_ATTEMPTS[ip] = {"count": 1, "start": now}
        else:
            record["count"] += 1


def clear_login_failures(ip: str) -> None:
    with LOGIN_LOCK:
        LOGIN_ATTEMPTS.pop(ip, None)


def unique_labels(*groups) -> list:
    seen = set()
    labels = []
    for group in groups:
        for value in group:
            text = str(value or "").strip()
            key = text.lower()
            if not text or key in seen:
                continue
            seen.add(key)
            labels.append(text)
    return sorted(labels, key=str.lower)


def dashboard_redirect_args(form=None) -> dict:
    source = form if form is not None else request.form
    return {
        "status": source.get("status_filter") or source.get("status") or "Pending",
        "q": source.get("q", ""),
        "type": source.get("type_filter") or source.get("type") or "",
        "from": source.get("date_from") or source.get("from") or "",
        "to": source.get("date_to") or source.get("to") or "",
        "dept": source.get("dept_filter") or source.get("dept") or "",
        "team": source.get("team_filter") or source.get("team") or "",
    }


def can_review_department(manager: dict, department: str) -> bool:
    if is_hr(manager):
        return True
    return department == manager.get("department")


def is_hr(manager: dict) -> bool:
    return manager.get("role") == "hr" or manager.get("department") == "ALL"


def manager_role(manager: dict) -> str:
    if manager.get("role"):
        return manager["role"]
    return "hr" if manager.get("department") == "ALL" else "department"


def branch_manager_index() -> dict:
    """Sales branch managers flagged by HR, cached for the current request."""
    if "branch_managers" in g:
        return g.branch_managers
    by_device = set()
    by_department = set()
    teams = set()
    for employee in user_store.list_employees():
        if not employee.get("active", True) or not employee.get("branch_manager"):
            continue
        department = (employee.get("department") or "").strip().lower()
        fingerprint = user_store.normalize_fingerprint_id(employee.get("fingerprint"))
        by_device.add((user_store.normalize_device(employee.get("device") or ""), fingerprint))
        by_department.add((department, fingerprint))
        if employee.get("team"):
            teams.add((department, employee["team"].strip().lower()))
    g.branch_managers = {"by_device": by_device, "by_department": by_department, "teams": teams}
    return g.branch_managers


def is_branch_manager_row(row: dict) -> bool:
    index = branch_manager_index()
    fingerprint = user_store.normalize_fingerprint_id(row.get("Fingerprint Number"))
    if not fingerprint:
        return False
    device = user_store.normalize_device(row.get("Device") or "")
    if device:
        return (device, fingerprint) in index["by_device"]
    department = str(row.get("Department") or "").strip().lower()
    return (department, fingerprint) in index["by_department"]


def can_review_row(manager: dict, row: dict) -> bool:
    department = str(row.get("Department") or "").strip()
    if not can_review_department(manager, department):
        return False
    role = manager_role(manager)
    if role == "hr":
        return True
    team = str(row.get("Team") or "").strip().lower()
    sales = attendance.is_sales_department(department)
    if role != "team":
        # Sales manager reviews branch managers only, once HR has flagged at least one.
        if not sales or not team:
            return True
        if not branch_manager_index()["teams"]:
            return True
        return is_branch_manager_row(row)
    if team != str(manager.get("team") or "").strip().lower():
        return False
    return not (sales and is_branch_manager_row(row))


def filter_visible_rows(manager: dict, rows: list) -> list:
    return [row for row in rows if can_review_row(manager, row)]


def teams_for_form() -> dict:
    by_label = user_store.teams_by_department()
    return {
        item["value"]: by_label.get(item["label"], [])
        for item in all_departments()
    }


def form_employee_directory() -> list:
    now = time.time()
    if now - FORM_META_CACHE["at"] < FORM_META_SECONDS:
        return FORM_META_CACHE["directory"]
    labels_to_value = {
        item["label"].strip().lower(): item["value"]
        for item in all_departments(active_only=True)
    }
    rows = []
    for employee in user_store.list_employees():
        if not employee.get("active", True):
            continue
        department_value = labels_to_value.get((employee.get("department") or "").strip().lower(), "")
        if not department_value:
            continue
        rows.append({
            "fingerprint": employee["fingerprint"],
            "name": employee["name"],
            "department": department_value,
            "team": employee.get("team") or "",
            "device": employee.get("device") or "",
            "normal_rules": bool(employee.get("normal_rules")),
        })
    FORM_META_CACHE["directory"] = rows
    FORM_META_CACHE["holidays"] = user_store.holiday_map()
    FORM_META_CACHE["at"] = now
    return rows


def official_holidays_for_form() -> dict:
    now = time.time()
    if now - FORM_META_CACHE["at"] < FORM_META_SECONDS:
        return FORM_META_CACHE["holidays"]
    form_employee_directory()
    return FORM_META_CACHE["holidays"]


def sales_department_values() -> list:
    return [
        item["value"]
        for item in all_departments()
        if attendance.is_sales_department(item["label"]) or attendance.is_sales_department(item["value"])
    ]


def track_is_limited(ip: str) -> bool:
    return _rate_limited(
        TRACK_ATTEMPTS,
        TRACK_LOCK,
        ip or "unknown",
        MAX_TRACK_ATTEMPTS,
        TRACK_WINDOW_SECONDS,
    )


def _rate_limited(store: dict, lock: Lock, key: str, max_count: int, window_seconds: int) -> bool:
    if not key:
        return True
    now = time.time()
    with lock:
        record = store.get(key)
        if not record or now - record["start"] > window_seconds:
            store[key] = {"count": 1, "start": now}
            return False
        record["count"] += 1
        return record["count"] > max_count


def form_fingerprint_day_is_limited(fingerprint: str) -> bool:
    return _rate_limited(
        FORM_FP_DAY_ATTEMPTS,
        FORM_SUBMIT_LOCK,
        normalize_fingerprint(fingerprint),
        form_daily_limit(),
        FORM_FP_DAY_WINDOW_SECONDS,
    )


def turnstile_site_key() -> str:
    return (os.getenv("TURNSTILE_SITE_KEY", "") or "").strip().strip('"').strip("'")


def turnstile_secret_key() -> str:
    return (os.getenv("TURNSTILE_SECRET_KEY", "") or "").strip().strip('"').strip("'")


def turnstile_is_configured() -> bool:
    return bool(turnstile_site_key() and turnstile_secret_key())


def _turnstile_token_from_request() -> str:
    for name in ("turnstile_token", "cf-turnstile-response"):
        for raw in request.form.getlist(name):
            token = str(raw or "").strip()
            if token:
                return token
    return ""


def turnstile_is_valid() -> tuple[bool, str]:
    """Verify Cloudflare Turnstile when keys are configured; skip when not set (local/dev)."""
    secret = turnstile_secret_key()
    if not secret:
        return True, ""
    token = _turnstile_token_from_request()
    if not token:
        return False, "missing_token"
    try:
        # Do not send remoteip — wrong IP behind proxies often breaks verification.
        response = requests.post(
            TURNSTILE_VERIFY_URL,
            data={
                "secret": secret,
                "response": token,
            },
            timeout=10,
        )
        try:
            data = response.json()
        except Exception:
            snippet = (response.text or "")[:240]
            (BASE_DIR / "turnstile_error.log").write_text(
                f"http_{response.status_code}:{snippet}",
                encoding="utf-8",
            )
            return False, f"http_{response.status_code}"
    except Exception as exc:
        (BASE_DIR / "turnstile_error.log").write_text(str(exc), encoding="utf-8")
        return False, "verify_error"
    if data.get("success"):
        return True, ""
    codes = ",".join(str(c) for c in (data.get("error-codes") or [])) or "failed"
    (BASE_DIR / "turnstile_error.log").write_text(
        f"{codes}|token_len={len(token)}|site_len={len(turnstile_site_key())}|secret_len={len(secret)}",
        encoding="utf-8",
    )
    return False, codes


def turnstile_failure_message(reason: str) -> str:
    reason = (reason or "").strip()
    if reason == "missing_token":
        return "Please complete the security check, then submit again."
    if "invalid-input-secret" in reason or "missing-input-secret" in reason:
        return (
            "TURNSTILE_SECRET_KEY on the server is wrong. "
            "Copy Secret Key from the same Cloudflare widget as the Site Key."
        )
    if "invalid-input-response" in reason:
        return (
            "Security token rejected (invalid-input-response). "
            "Site Key and Secret Key must be from the same widget, then restart the app."
        )
    if "hostname-mismatch" in reason:
        return "Add form.be-group.com to the Turnstile widget hostnames, then try again."
    if "timeout-or-duplicate" in reason:
        return "Security check expired. Refresh, wait for Success, then submit once."
    if reason.startswith("http_") or reason == "verify_error":
        return (
            f"Server could not reach Cloudflare verification ({reason}). "
            "Check outbound HTTPS from the host."
        )
    return f"Security check failed ({reason or 'unknown'}). Refresh, wait for Success, then submit once."


def turnstile_session_ok() -> bool:
    if not turnstile_is_configured():
        return True
    at = session.get("turnstile_ok_at")
    if not at:
        return False
    try:
        return (time.time() - float(at)) < TURNSTILE_PASS_SECONDS
    except (TypeError, ValueError):
        return False


def mark_turnstile_ok() -> None:
    session["turnstile_ok_at"] = time.time()


def enforce_turnstile(*, allow_session: bool = False) -> bool:
    """Return True when the request must be blocked."""
    if not turnstile_is_configured():
        return False
    if allow_session and turnstile_session_ok():
        return False
    ok, reason = turnstile_is_valid()
    if ok:
        mark_turnstile_ok()
        return False
    flash(turnstile_failure_message(reason), "error")
    return True


def lookup_is_limited(ip: str) -> bool:
    return _rate_limited(
        LOOKUP_ATTEMPTS,
        LOOKUP_LOCK,
        ip or "unknown",
        MAX_LOOKUPS_PER_IP,
        LOOKUP_WINDOW_SECONDS,
    )


def mark_form_opened() -> None:
    session["form_opened_at"] = time.time()


def form_opened_too_fast() -> bool:
    opened = session.get("form_opened_at")
    if not opened:
        return True
    try:
        elapsed = time.time() - float(opened)
    except (TypeError, ValueError):
        return True
    return elapsed < MIN_FORM_FILL_SECONDS


def request_span_days(start_date: str, end_date: str) -> int | None:
    try:
        begin = datetime.strptime(start_date, "%Y-%m-%d")
        finish = datetime.strptime(end_date or start_date, "%Y-%m-%d")
    except ValueError:
        return None
    return (finish - begin).days + 1


def employees_for_fingerprint_lookup(fingerprint: str) -> list:
    fp = user_store.normalize_fingerprint_id(fingerprint)
    if not fp:
        return []
    labels_to_value = {
        item["label"].strip().lower(): item["value"]
        for item in all_departments(active_only=True)
    }
    people = [employee for employee in user_store.list_employees() if employee.get("active", True)]
    celebrants: dict[str, list[tuple[int, str]]] = {}
    for employee in people:
        if not user_store.birthday_is_today(employee.get("birthday") or ""):
            continue
        department_key = (employee.get("department") or "").strip().lower()
        if department_key:
            celebrants.setdefault(department_key, []).append((employee["id"], employee["name"]))
    rows = []
    for employee in people:
        if user_store.normalize_fingerprint_id(employee.get("fingerprint")) != fp:
            continue
        department_value = labels_to_value.get((employee.get("department") or "").strip().lower(), "")
        if not department_value:
            continue
        department_key = (employee.get("department") or "").strip().lower()
        colleague_birthdays = sorted(
            (
                name
                for person_id, name in celebrants.get(department_key, [])
                if person_id != employee["id"]
            ),
            key=str.lower,
        )
        rows.append({
            "fingerprint": employee["fingerprint"],
            "name": employee["name"],
            "department": department_value,
            "team": employee.get("team") or "",
            "device": employee.get("device") or "",
            "normal_rules": bool(employee.get("normal_rules")),
            "birthday_today": user_store.birthday_is_today(employee.get("birthday") or ""),
            "colleague_birthdays": colleague_birthdays,
        })
    return rows


def index_context(form) -> dict:
    mark_form_opened()
    identity = employee_identity(current_employee())
    if identity:
        form = {
            **(dict(form.items()) if form else {}),
            "fingerprint_id": identity["fingerprint"],
            "department": identity["department"],
            "team": identity["team"],
            "device": identity["device"],
            "name": identity["name"],
        }
    return {
        "employee_identity": identity,
        "leave_groups": leave_groups_for_form(),
        "departments": all_departments(),
        "teams_by_department": teams_for_form(),
        "official_holidays": official_holidays_for_form(),
        "sales_department_values": sales_department_values(),
        "sales_blocked_request_types": sorted(SALES_BLOCKED_REQUEST_TYPES),
        "max_notes_chars": MAX_NOTES_CHARS,
        "date_span_limits": DATE_SPAN_LIMITS,
        "form": form,
        **today_values(),
    }


@app.context_processor
def inject_security():
    manager = session.get("manager")
    try:
        payroll_adjustments_url = url_for("payroll_adjustments_admin")
    except Exception:
        payroll_adjustments_url = "/payroll-adjustments"
    configured = turnstile_is_configured()
    return {
        "csrf_token": get_csrf_token(),
        "lookup_ticket": ensure_lookup_ticket(),
        "is_hr": bool(manager and is_hr(manager)),
        "can_manage_kpi": can_manage_kpi(manager),
        "can_propose_employee_changes": can_propose_employee_changes(manager),
        "payroll_adjustments_url": payroll_adjustments_url,
        "turnstile_site_key": turnstile_site_key() if configured else "",
        "turnstile_session_ok": turnstile_session_ok() if configured else True,
    }


@app.before_request
def require_csrf_on_writes():
    if request.method in {"GET", "HEAD", "OPTIONS"}:
        return None
    endpoint = request.endpoint or ""
    if endpoint == "static" or endpoint.startswith("static"):
        return None
    if not csrf_is_valid():
        if request.path.startswith("/api/") or request.accept_mimetypes.best == "application/json":
            return jsonify({"ok": False, "error": "csrf", "employees": []}), 403
        flash("The form expired. Please refresh and try again.", "error")
        target = request.referrer or url_for("index")
        return redirect(target)
    return None


@app.errorhandler(500)
def handle_server_error(exc):
    log_path = BASE_DIR / "passenger_error.log"
    try:
        import traceback
        log_path.write_text(traceback.format_exc(), encoding="utf-8")
    except OSError:
        pass
    return "Internal Server Error", 500


def sheet_api(payload: dict) -> dict:
    webhook = webhook_url()
    if not webhook:
        raise RuntimeError("Google Sheet is not connected")

    payload = dict(payload)
    payload["secret"] = sheet_secret()
    if not payload["secret"]:
        raise RuntimeError("Sheet secret is not configured")

    response = SHEET_SESSION.post(webhook, json=payload, timeout=(8, 45))
    response.raise_for_status()
    try:
        data = json.loads(response.text or "{}")
    except json.JSONDecodeError as exc:
        raise RuntimeError("Invalid sheet response") from exc
    # Some older deployments return {"ok": true} without extra fields.
    if "ok" in data and not data.get("ok"):
        raise RuntimeError(data.get("error") or "Google Sheet did not confirm the save")
    action = str(payload.get("action") or "create").strip() or "create"
    if action == "ping":
        if not data.get("ping") or data.get("version") != SHEET_SCRIPT_VERSION:
            raise RuntimeError(
                "Google Apps Script is outdated. Paste google_sheet_script.gs, then Deploy → Manage deployments → Edit → New version → Deploy."
            )
        return data
    if action == "list" and "rows" not in data:
        raise RuntimeError(
            "Google Apps Script is outdated. Open the sheet script editor, paste google_sheet_script.gs, then Deploy → Manage deployments → Edit → New version."
        )
    if action == "create" and "duplicate" not in data and not data.get("conflict") and not data.get("saturday_month"):
        raise RuntimeError(
            "Google Apps Script is outdated. Open the sheet script editor, paste google_sheet_script.gs, then Deploy → Manage deployments → Edit → New version."
        )
    return data


@app.after_request
def set_security_headers(response):
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    if request.path.startswith("/static/"):
        response.headers["Cache-Control"] = "public, max-age=604800"
    return response


def save_submission(row: dict) -> dict:
    payload = dict(row)
    payload["action"] = "create"
    data = sheet_api(payload)
    ROWS_CACHE.clear()
    TRACK_CACHE.clear()
    return data


def merge_local_requests(sheet_rows: list, department: str = "ALL") -> list:
    """Build request list for the app. Sheet rows are ignored — DB is source of truth."""
    del sheet_rows  # kept for call-site compatibility; sheet is display-only
    local_rows = user_store.form_request_sheet_rows(department)
    merged = [row for row in local_rows if not is_spam_request_row(row)]
    merged.sort(key=row_submitted_key, reverse=True)
    return merged


SPAM_NOTE_MARKERS = (
    "hacking beeeeee",
    "haking beeee",
    "hacking beeee",
    "hacking be",
    "hacked by",
    "sqlmap",
    "<script",
    "</script",
    "javascript:",
    "onerror=",
    "union select",
    "drop table",
    "base64_decode",
    "eval(",
    "wget http",
    "curl http",
)

_SPAM_REPEAT_RE = re.compile(r"(.)\1{8,}", re.IGNORECASE)
_SPAM_URL_RE = re.compile(r"https?://|www\.", re.IGNORECASE)


def is_spam_request_row(row: dict) -> bool:
    notes = str(row.get("Notes") or row.get("notes") or "").strip()
    if not notes:
        return False
    lowered = notes.lower()
    if any(marker in lowered for marker in SPAM_NOTE_MARKERS):
        return True
    if len(_SPAM_URL_RE.findall(notes)) >= 2:
        return True
    if _SPAM_REPEAT_RE.search(notes):
        return True
    letters = sum(1 for ch in notes if ch.isalpha())
    if len(notes) >= 24 and letters / max(len(notes), 1) < 0.28:
        return True
    return False


def purge_spam_form_requests() -> int:
    return user_store.delete_form_requests_by_notes(SPAM_NOTE_MARKERS)


def merge_local_lookup(sheet_rows: list, fingerprint: str, name: str = "") -> list:
    """Track/lookup from DB only. Sheet is display-only."""
    del sheet_rows
    local_rows = user_store.lookup_form_request_sheet_rows(fingerprint, name)
    merged = [row for row in local_rows if not is_spam_request_row(row)]
    merged.sort(key=row_submitted_key, reverse=True)
    return merged[:TRACK_LIMIT]


def _norm_conflict_text(value) -> str:
    return str(value or "").strip().lower()


def _norm_conflict_date(value) -> str:
    return str(value or "").strip().split(" ")[0]


def _dates_overlap(from_a, to_a, from_b, to_b) -> bool:
    start_a = from_a or to_a
    end_a = to_a or from_a
    start_b = from_b or to_b
    end_b = to_b or from_b
    if not start_a or not start_b:
        return False
    return start_a <= end_b and start_b <= end_a


def _request_days_overlap(
    from_a,
    to_a,
    type_a: str,
    from_b,
    to_b,
    type_b: str,
) -> bool:
    days_a = set(attendance.request_days(from_a or to_a, to_a or from_a, type_a))
    days_b = set(attendance.request_days(from_b or to_b, to_b or from_b, type_b))
    return bool(days_a & days_b)


def _payroll_cycle_start(date_text: str) -> str:
    text = _norm_conflict_date(date_text)
    try:
        day = datetime.strptime(text, "%Y-%m-%d")
    except ValueError:
        return ""
    return cycle_start_for(day).strftime("%Y-%m-%d")


def check_create_conflicts(data: dict, existing_rows: list, exclude_request_ids: set | None = None) -> dict:
    fingerprint = normalize_fingerprint(data.get("fingerprint_id"))
    device = str(data.get("device") or "").strip()
    request_type = _norm_conflict_text(data.get("request_type"))
    from_date = _norm_conflict_date(data.get("start_date"))
    to_date = _norm_conflict_date(data.get("end_date"))
    punch_in = _norm_conflict_text(data.get("punch_in_time"))
    punch_out = _norm_conflict_text(data.get("punch_out_time"))
    from_time = _norm_conflict_text(data.get("from_time"))
    to_time = _norm_conflict_text(data.get("to_time"))
    covering_types = attendance.COVERING_TYPES
    punch_types = {"missing punch in", "missing punch out"}
    new_is_saturday = request_type == "monthly saturday work"
    new_is_covering = request_type in covering_types
    new_is_punch = request_type in punch_types
    new_is_excuse = request_type == "personal excuse"
    new_takes_saturday = new_is_saturday or attendance.is_saturday_vacation(from_date, to_date, request_type)
    cycle = _payroll_cycle_start(from_date) if new_takes_saturday else ""
    excluded = {
        str(item or "").strip()
        for item in (exclude_request_ids or set())
        if str(item or "").strip()
    }

    duplicate = False
    day_conflict = False
    day_conflict_with = ""
    punch_cover_conflict = False
    saturday_conflict = False

    for row in existing_rows:
        if str(row.get("Status") or "").strip() == "Rejected":
            continue
        row_id = str(row.get("Request ID") or row.get("request_id") or "").strip()
        if row_id and row_id in excluded:
            continue
        if normalize_fingerprint(row.get("Fingerprint Number") or row.get("fingerprint_id")) != fingerprint:
            continue
        row_device = str(row.get("Device") or row.get("device") or "").strip()
        if device and row_device and row_device.lower() != device.lower():
            continue

        existing_type = _norm_conflict_text(row.get("Request Type") or row.get("request_type"))
        existing_from = _norm_conflict_date(row.get("From Date") or row.get("start_date"))
        existing_to = _norm_conflict_date(row.get("To Date") or row.get("end_date"))

        existing_takes_saturday = existing_type == "monthly saturday work" or attendance.is_saturday_vacation(
            existing_from, existing_to, existing_type
        )
        if (
            new_takes_saturday
            and cycle
            and existing_takes_saturday
            and _payroll_cycle_start(existing_from) == cycle
        ):
            return {"duplicate": True, "saturday_month": True}

        if (
            not duplicate
            and existing_type == request_type
            and existing_from == from_date
            and existing_to == to_date
            and _norm_conflict_text(row.get("Punch In Time") or row.get("punch_in_time")) == punch_in
            and _norm_conflict_text(row.get("Punch Out Time") or row.get("punch_out_time")) == punch_out
            and _norm_conflict_text(row.get("From Time") or row.get("from_time")) == from_time
            and _norm_conflict_text(row.get("To Time") or row.get("to_time")) == to_time
        ):
            duplicate = True

        if not _request_days_overlap(
            from_date,
            to_date,
            request_type,
            existing_from,
            existing_to,
            existing_type,
        ):
            continue

        existing_is_covering = existing_type in covering_types
        existing_is_punch = existing_type in punch_types
        existing_is_excuse = existing_type == "personal excuse"

        # Full-day requests cannot share a day (vacation + mission, remote + sick, etc.).
        if new_is_covering and existing_is_covering:
            day_conflict = True
            day_conflict_with = existing_type
        # Excuse / punch cannot sit on a covered leave day.
        if (new_is_excuse or new_is_punch) and existing_is_covering:
            day_conflict = True
            day_conflict_with = existing_type
        if new_is_covering and (existing_is_excuse or existing_is_punch):
            day_conflict = True
            day_conflict_with = existing_type
        if new_is_punch and existing_is_covering:
            punch_cover_conflict = True
            day_conflict_with = existing_type
        if new_is_covering and existing_is_punch:
            punch_cover_conflict = True
            day_conflict_with = existing_type
        if new_is_saturday and existing_is_covering:
            saturday_conflict = True
            day_conflict_with = existing_type
        if new_is_covering and existing_type == "monthly saturday work":
            saturday_conflict = True
            day_conflict_with = existing_type

    if duplicate:
        return {"duplicate": True}
    if day_conflict:
        return {
            "conflict": True,
            "conflict_type": "day_overlap",
            "conflict_with": day_conflict_with,
        }
    if punch_cover_conflict:
        return {
            "conflict": True,
            "conflict_type": "punch_cover",
            "conflict_with": day_conflict_with,
        }
    if saturday_conflict:
        return {
            "conflict": True,
            "conflict_type": "saturday",
            "conflict_with": day_conflict_with,
        }
    return {}


def conflict_type_label(request_type: str) -> str:
    text = _norm_conflict_text(request_type)
    labels = {
        "work remotely": "Work Remotely",
        "business mission": "Business Mission",
        "sick leave": "Sick Leave",
        "unpaid leave": "Unpaid Leave",
        "annual vacation": "Annual Vacation",
        "sickness vacation": "Sickness Vacation",
        "missing punch in": "Missing Punch In",
        "missing punch out": "Missing Punch Out",
        "monthly saturday work": "Monthly Saturday Work",
        "personal excuse": "Personal Excuse",
    }
    return labels.get(text, (request_type or "another request").strip() or "another request")


def conflict_source_rows(fingerprint: str) -> list:
    # Database only — Google Sheet is a display mirror, not a conflict source.
    return user_store.form_requests_as_sheet_rows(fingerprint)


def sync_one_form_request(row: dict) -> dict:
    """Push one local form request to Google Sheet. Returns sync result info."""
    request_id = str(row.get("request_id") or "").strip()
    payload = user_store.form_request_to_payload(row)
    result = save_submission(payload)
    if result.get("saturday_month"):
        user_store.mark_form_request_blocked(request_id, "saturday_month")
        return {"ok": False, "blocked": "saturday_month"}
    if result.get("conflict"):
        reason = result.get("conflict_type") or "conflict"
        user_store.mark_form_request_blocked(request_id, str(reason))
        return {"ok": False, "blocked": reason}
    user_store.mark_form_request_synced(request_id)
    ROWS_CACHE.clear()
    TRACK_CACHE.clear()
    status = (row.get("status") or "Pending").strip() or "Pending"
    if status in {"Approved", "Rejected"}:
        try:
            sheet_api(
                {
                    "action": "set_status",
                    "items": [{
                        "request_id": request_id,
                        "department": row.get("department") or "",
                    }],
                    "status": status,
                    "reviewed_by": row.get("reviewed_by") or "",
                    "reason": row.get("rejection_reason") or "",
                }
            )
        except Exception as exc:
            (BASE_DIR / "sheet_error.log").write_text(str(exc), encoding="utf-8")
    return {"ok": True, "result": result}


def sync_pending_form_requests(limit: int = 8) -> int:
    if not SHEET_SYNC_LOCK.acquire(blocking=False):
        return 0
    synced = 0
    try:
        for row in user_store.pending_form_requests(limit):
            request_id = row.get("request_id") or ""
            try:
                outcome = sync_one_form_request(row)
                if outcome.get("ok"):
                    synced += 1
            except Exception as exc:
                user_store.bump_form_request_sync_attempt(request_id, str(exc))
                (BASE_DIR / "sheet_error.log").write_text(str(exc), encoding="utf-8")
                continue
    finally:
        SHEET_SYNC_LOCK.release()
    return synced


def schedule_sheet_sync() -> None:
    if SHEET_SYNC_LOCK.locked():
        return
    if not user_store.has_pending_form_requests():
        return
    # Prefer syncing inside the request when possible; thread is only a fallback.
    Thread(target=sync_pending_form_requests, kwargs={"limit": 8}, daemon=True).start()


def flush_sheet_sync(limit: int = 25) -> int:
    """Run sync in the current process/request (Passenger-safe)."""
    total = 0
    for _ in range(4):
        done = sync_pending_form_requests(limit)
        total += done
        if done <= 0 or not user_store.has_pending_form_requests():
            break
    return total


def submission_fingerprint(row: dict) -> str:
    return "|".join([
        str(row.get("fingerprint_id") or ""),
        str(row.get("device") or ""),
        str(row.get("department") or ""),
        str(row.get("request_type") or ""),
        str(row.get("start_date") or ""),
        str(row.get("end_date") or ""),
        str(row.get("from_time") or ""),
        str(row.get("to_time") or ""),
        str(row.get("punch_in_time") or ""),
        str(row.get("punch_out_time") or ""),
    ])


def claim_submission(key: str) -> bool:
    now = time.time()
    with RECENT_LOCK:
        expired = [item for item, stamp in RECENT_SUBMISSIONS.items() if now - stamp > DEDUP_SECONDS]
        for item in expired:
            RECENT_SUBMISSIONS.pop(item, None)
        if key in RECENT_SUBMISSIONS:
            return False
        RECENT_SUBMISSIONS[key] = now
        return True


def list_requests(department: str) -> list:
    """Dashboard / closing list from the database only. Sheet is write/display only."""
    schedule_sheet_sync()
    return merge_local_requests([], department)


def set_request_status(items: list, status: str, reviewed_by: str, reason: str = "") -> dict:
    local_by_id = user_store.get_form_requests_by_ids(
        [item.get("request_id") for item in items]
    )
    user_store.update_form_request_statuses(items, status, reviewed_by, reason)
    google_items = []
    for item in items:
        request_id = str(item.get("request_id") or "").strip()
        local = local_by_id.get(request_id)
        if local and local.get("sync_status") != "synced":
            continue
        google_items.append(item)
    sheet_ok = True
    sheet_error = ""
    if google_items:
        try:
            sheet_api(
                {
                    "action": "set_status",
                    "items": google_items,
                    "status": status,
                    "reviewed_by": reviewed_by,
                    "reason": reason,
                }
            )
        except Exception as exc:
            sheet_ok = False
            sheet_error = str(exc)
            (BASE_DIR / "sheet_error.log").write_text(sheet_error, encoding="utf-8")
    ROWS_CACHE.clear()
    TRACK_CACHE.clear()
    return {"sheet_ok": sheet_ok, "sheet_error": sheet_error, "count": len(items)}


def normalize_fingerprint(value) -> str:
    text = str(value or "").strip()
    if text.endswith(".0") and text[:-2].replace(".", "").isdigit():
        text = text[:-2]
    return text


def row_submitted_key(row: dict) -> str:
    return str(row.get("Submitted At") or row.get("From Date") or "")


def lookup_by_fingerprint(fingerprint: str, name: str = "") -> list:
    """Track lookup from the database only. Sheet is write/display only."""
    schedule_sheet_sync()
    now = time.time()
    cache_key = f"{normalize_fingerprint(fingerprint)}|{user_store.normalize_person_name(name)}"
    cached = TRACK_CACHE.get(cache_key)
    if cached and now - cached["at"] < TRACK_CACHE_SECONDS:
        return list(cached["rows"])
    rows = merge_local_lookup([], fingerprint, name)
    TRACK_CACHE[cache_key] = {"at": now, "rows": rows}
    return list(rows)


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("manager"):
            return redirect(url_for("login"))
        return view(*args, **kwargs)

    return wrapped


EMPLOYEE_COOKIE = "be_employee"
EMPLOYEE_SESSION_DAYS = 30
EMPLOYEE_COOKIE_SALT = "employee-auth-v1"


def employee_serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(app.secret_key, salt=EMPLOYEE_COOKIE_SALT)


def current_employee() -> dict | None:
    if "employee" in g:
        return g.employee
    employee = None
    token = request.cookies.get(EMPLOYEE_COOKIE, "")
    if token:
        try:
            data = employee_serializer().loads(token, max_age=EMPLOYEE_SESSION_DAYS * 86400)
        except (BadSignature, SignatureExpired):
            data = None
        if isinstance(data, dict):
            found = user_store.find_employee_by_id(data.get("id"))
            if (
                found
                and found.get("active")
                and int(found.get("pin_version") or 0) == int(data.get("v", -1))
            ):
                employee = found
    g.employee = employee
    return employee


def set_employee_cookie(response, employee: dict):
    token = employee_serializer().dumps({"id": employee["id"], "v": int(employee.get("pin_version") or 0)})
    response.set_cookie(
        EMPLOYEE_COOKIE,
        token,
        max_age=EMPLOYEE_SESSION_DAYS * 86400,
        httponly=True,
        secure=bool(app.config.get("SESSION_COOKIE_SECURE")),
        samesite="Lax",
    )
    return response


def clear_employee_cookie(response):
    response.delete_cookie(EMPLOYEE_COOKIE, httponly=True, samesite="Lax",
                           secure=bool(app.config.get("SESSION_COOKIE_SECURE")))
    return response


def employee_department_value(employee: dict) -> str:
    label = (employee.get("department") or "").strip().lower()
    for item in all_departments(active_only=True):
        if item["label"].strip().lower() == label:
            return item["value"]
    return ""


def employee_identity(employee: dict | None) -> dict | None:
    """Identity fields the form/Track JS expects, for a logged-in employee."""
    if not employee:
        return None
    return {
        "fingerprint": employee["fingerprint"],
        "name": employee["name"],
        "department": employee_department_value(employee),
        "department_label": employee.get("department") or "",
        "team": employee.get("team") or "",
        "device": employee.get("device") or "",
        "normal_rules": bool(employee.get("normal_rules")),
        "birthday_today": user_store.birthday_is_today(employee.get("birthday") or ""),
        "colleague_birthdays": user_store.colleague_birthday_names(
            employee.get("department") or "",
            employee.get("id"),
        ),
    }


EMPLOYEE_LOGIN_NEXT = {"index", "track"}


def employee_login_redirect(next_endpoint: str):
    return redirect(url_for("employee_login", next=next_endpoint))


def employee_pin_setup_redirect(next_endpoint: str):
    return redirect(url_for("employee_change_pin", next=next_endpoint))


def hr_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        manager = session.get("manager")
        if not manager:
            return redirect(url_for("login"))
        if not is_hr(manager):
            flash("Only HR can manage team leaders.", "error")
            return redirect(url_for("dashboard"))
        return view(*args, **kwargs)

    return wrapped


@app.route("/manifest.webmanifest")
def pwa_manifest():
    response = send_from_directory(BASE_DIR / "static", "manifest.webmanifest")
    response.headers["Content-Type"] = "application/manifest+json"
    return response


@app.route("/sw.js")
def pwa_service_worker():
    response = send_from_directory(BASE_DIR / "static", "sw.js")
    response.headers["Content-Type"] = "application/javascript"
    response.headers["Service-Worker-Allowed"] = "/"
    response.headers["Cache-Control"] = "no-cache"
    return response


@app.route("/", methods=["GET", "POST"])
def index():
    employee = current_employee()
    if not employee and user_store.employee_pin_required():
        return employee_login_redirect("index")
    if employee and not employee.get("has_pin"):
        return employee_pin_setup_redirect("index")
    schedule_sheet_sync()
    options = option_lookup()

    if request.method == "POST":
        if not csrf_is_valid():
            flash("The form expired. Please refresh and try again.", "error")
            return render_template("index.html", **index_context(request.form))

        if form_opened_too_fast() and not turnstile_is_configured():
            flash("Please take a moment to fill the form, then try again.", "error")
            return render_template("index.html", **index_context(request.form))

        if enforce_turnstile(allow_session=False):
            return render_template("index.html", **index_context(request.form))

        fingerprint_id = request.form.get("fingerprint_id", "").strip()
        name = request.form.get("name", "").strip()
        department = request.form.get("department", "").strip()
        team = request.form.get("team", "").strip()
        request_type = request.form.get("request_type", "").strip()
        request_date = request.form.get("request_date", "").strip() or datetime.now().strftime("%Y-%m-%d")
        punch_in_time = request.form.get("punch_in_time", "").strip()
        punch_out_time = request.form.get("punch_out_time", "").strip()
        from_time = request.form.get("from_time", "").strip()
        to_time = request.form.get("to_time", "").strip()
        start_date = request.form.get("start_date", "").strip()
        end_date = request.form.get("end_date", "").strip()
        notes = request.form.get("notes", "").strip()
        identity = employee_identity(employee)
        if identity:
            fingerprint_id = identity["fingerprint"]
            name = identity["name"]
            department = identity["department"]
            team = identity["team"]
        if len(notes) > MAX_NOTES_CHARS:
            notes = notes[:MAX_NOTES_CHARS]
        if is_spam_request_row({"Notes": notes}):
            flash("Could not submit the request. Please try again.", "error")
            return render_template("index.html", **index_context({}))

        errors = []
        fingerprint_id = parse_fingerprint_id(fingerprint_id) or ""
        if not fingerprint_id:
            if request.form.get("fingerprint_id", "").strip():
                errors.append("Fingerprint number must be 1–10 digits only")
            else:
                errors.append("Fingerprint number is required")
        if not department:
            errors.append("Department is required")
        elif department not in department_maps()["values"]:
            errors.append("Please select a valid department")
        device = identity["device"] if identity else request.form.get("device", "").strip()
        if device:
            device = user_store.normalize_device(device)
        matched_department = ""
        matched = None
        if fingerprint_id and user_store.employee_count() and department in department_maps()["values"]:
            department_label = department_maps()["labels"].get(department, "")
            allowed_teams = [item["value"] for item in teams_for_form().get(department, [])]
            if allowed_teams and team and team not in allowed_teams:
                errors.append("Please select a valid team")
            matched = user_store.match_employee("", fingerprint_id, department_label, team, device)
            if not matched and name:
                matched = user_store.match_employee(name, fingerprint_id, department_label, team, device)
            if not matched:
                # Do not reveal whether the fingerprint exists in another department.
                errors.append(
                    "Fingerprint and department do not match our records. Ask HR if you need help."
                )
            else:
                fingerprint_id = matched["fingerprint"]
                device = matched["device"]
                matched_department = matched["department"] or department_label
                name = matched["name"]
                team = (matched.get("team") or "").strip()
        if name and not user_store.is_english_person_name(name):
            errors.append("Name must be in English letters only")
        elif not name and not errors:
            errors.append("Could not find your name for this fingerprint and department.")
        if department in department_maps()["values"] and not matched:
            allowed_teams = [item["value"] for item in teams_for_form().get(department, [])]
            if allowed_teams and team not in allowed_teams:
                errors.append("Please select your team leader")
            if not allowed_teams:
                team = ""
        if request_type not in options:
            errors.append("Request type is required")
        if today_values()["today_is_saturday"] and request_type and request_type != "monthly_saturday":
            errors.append("On Saturdays only Monthly Saturday Work can be submitted.")
        department_label = matched_department or department_maps()["labels"].get(department, "")
        uses_sales_exceptions = (
            attendance.is_sales_department(department_label)
            and not bool((matched or {}).get("normal_rules"))
        )
        if uses_sales_exceptions and request_type in SALES_BLOCKED_REQUEST_TYPES:
            errors.append("This request type is not available for Sales.")
        if request_type == "missing_punch_in" and not punch_in_time:
            errors.append("Actual punch-in time is required")
        if request_type == "missing_punch_out" and not punch_out_time:
            errors.append("Actual punch-out time is required")
        if request_type in SINGLE_DATE_TYPES and start_date:
            end_date = start_date
        if request_type in TIME_RANGE_TYPES:
            if not from_time:
                errors.append("From time is required")
            if not to_time:
                errors.append("To time is required")
        if request_type == "personal_excuse" and from_time and to_time:
            if not attendance.is_whole_hour_excuse(from_time, to_time):
                errors.append(
                    "Late excuse must be whole hours only (1–4 hours). Fractions are not allowed."
                )
            else:
                duration = attendance.excuse_duration_minutes(from_time, to_time) or 0
                if duration > attendance.MONTHLY_LATE_ALLOWANCE_MINUTES:
                    errors.append("Late excuse cannot exceed 4 hours in one request.")
                elif fingerprint_id and start_date:
                    exceed = personal_excuse_would_exceed(
                        fingerprint_id,
                        from_time,
                        to_time,
                        start_date,
                        end_date or start_date,
                        name=name,
                    )
                    if exceed:
                        errors.append(
                            "Personal Excuse allowance is 4 hours per payroll cycle (26th–25th). "
                            f"Used {attendance.format_hours(exceed['used'])}, "
                            f"remaining {attendance.format_hours(exceed['remaining'])}, "
                            f"this request needs {attendance.format_hours(exceed['duration'])}."
                        )
        if request_type in options:
            if not start_date:
                if request_type in SATURDAY_TYPES:
                    errors.append("Saturday date is required")
                elif request_type in PUNCH_TYPES:
                    errors.append("Date is required")
                else:
                    errors.append("From date is required")
            if request_type not in SINGLE_DATE_TYPES and not end_date:
                errors.append("To date is required")
        if start_date and end_date and start_date > end_date:
            errors.append("From date cannot be after To date")
        if start_date:
            today = datetime.now().date()
            try:
                begin = datetime.strptime(start_date, "%Y-%m-%d").date()
                finish = datetime.strptime(end_date or start_date, "%Y-%m-%d").date()
            except ValueError:
                begin = None
                finish = None
                errors.append("Please choose valid dates")
            if begin is not None:
                if (begin - today).days > MAX_REQUEST_FUTURE_DAYS:
                    errors.append(
                        f"Start date cannot be more than {MAX_REQUEST_FUTURE_DAYS} days in the future."
                    )
                if request_type not in PUNCH_TYPES and (today - begin).days > MAX_REQUEST_PAST_DAYS:
                    errors.append(
                        f"Start date cannot be more than {MAX_REQUEST_PAST_DAYS} days in the past."
                    )
                if finish is not None:
                    span = (finish - begin).days + 1
                    max_span = DATE_SPAN_LIMITS.get(request_type)
                    if max_span and span > max_span:
                        errors.append(
                            f"This request type cannot exceed {max_span} day(s). Shorten the date range."
                        )
        if request_type in PUNCH_TYPES:
            today = datetime.now().strftime("%Y-%m-%d")
            if start_date and start_date > today:
                errors.append("Missing punch cannot be submitted for a future date")
        if request_type in SATURDAY_TYPES and start_date:
            try:
                saturday = datetime.strptime(start_date, "%Y-%m-%d")
            except ValueError:
                saturday = None
                errors.append("Please choose a valid Saturday date")
            if saturday:
                if saturday.weekday() == 4:
                    errors.append("Friday is an off day. Choose the working Saturday instead.")
                elif saturday.weekday() != 5:
                    errors.append("Monthly Saturday Work must be a Saturday. Friday and Saturday are off except one Saturday per month.")
        if start_date:
            holiday_hits = user_store.holidays_touching(start_date, end_date or start_date)
            if holiday_hits:
                shown = holiday_hits[:3]
                labels = [
                    f"{item['day']}" + (f" ({item['name']})" if item["name"] != "Official holiday" else "")
                    for item in shown
                ]
                extra = f" and {len(holiday_hits) - 3} more" if len(holiday_hits) > 3 else ""
                errors.append(
                    "Requests cannot be submitted on official holidays: "
                    + ", ".join(labels)
                    + extra
                    + "."
                )
        if (
            request_type
            and request_type in options
            and request_type not in SATURDAY_TYPES
            and start_date
        ):
            type_en = (options.get(request_type) or {}).get("en") or request_type
            working_days = attendance.request_days(start_date, end_date or start_date, type_en)
            if not working_days:
                errors.append(
                    "Friday and Saturday are off. Choose working days, "
                    "or use Monthly Saturday Work (or a one-day Annual Vacation) for Saturday."
                )

        if errors:
            for error in errors:
                flash(error, "error")
            return render_template("index.html", **index_context(request.form))

        selected = options[request_type]
        row = {
            "request_id": uuid.uuid4().hex[:12].upper(),
            "submitted_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "fingerprint_id": fingerprint_id,
            "name": name,
            "department": department_label,
            "device": device,
            "request_type": selected["en"],
            "request_date": request_date,
            "punch_in_time": punch_in_time if request_type == "missing_punch_in" else "",
            "punch_out_time": punch_out_time if request_type == "missing_punch_out" else "",
            "from_time": from_time if request_type in TIME_RANGE_TYPES else "",
            "to_time": to_time if request_type in TIME_RANGE_TYPES else "",
            "start_date": start_date,
            "end_date": start_date if request_type in SINGLE_DATE_TYPES else end_date,
            "notes": notes,
            "status": "Pending",
            "team": team,
        }
        if not claim_submission(submission_fingerprint(row)):
            flash("This request was already submitted.", "error")
            return render_template("index.html", **index_context(request.form))

        conflict = check_create_conflicts(row, conflict_source_rows(fingerprint_id))
        if conflict.get("saturday_month"):
            flash(
                "Only one Saturday is allowed per month (26th to 25th): either Monthly Saturday Work "
                "or an Annual Vacation on a Saturday. You already submitted one.",
                "error",
            )
            return render_template("index.html", **index_context(request.form))
        if conflict.get("duplicate"):
            flash("This request was already submitted.", "error")
            return render_template("index.html", **index_context(request.form))
        if conflict.get("conflict"):
            other = conflict_type_label(conflict.get("conflict_with") or "")
            if conflict.get("conflict_type") == "saturday":
                flash(
                    f"This Saturday overlaps another request ({other}). Choose a different date.",
                    "error",
                )
            elif conflict.get("conflict_type") == "day_overlap":
                flash(
                    f"This request overlaps another request on the same day ({other}). "
                    "You cannot submit conflicting requests for the same dates.",
                    "error",
                )
            elif conflict.get("conflict_type") == "punch_cover":
                flash(
                    f"Missing Punch cannot be submitted on a day already covered by {other}.",
                    "error",
                )
            else:
                flash(
                    f"This request conflicts with an existing request ({other}) on the same day.",
                    "error",
                )
            return render_template("index.html", **index_context(request.form))

        if form_fingerprint_day_is_limited(fingerprint_id):
            flash(
                f"Daily limit reached for this fingerprint ({form_daily_limit()} requests per day). "
                "Please try again tomorrow or contact HR.",
                "error",
            )
            return render_template("index.html", **index_context(request.form))

        try:
            user_store.create_form_request(row)
        except Exception as exc:
            (BASE_DIR / "sheet_error.log").write_text(str(exc), encoding="utf-8")
            flash("Could not save the request. Please try again.", "error")
            return render_template("index.html", **index_context(request.form))

        # Sync immediately in this request (Passenger kills background threads).
        try:
            sync_one_form_request(row)
        except Exception as exc:
            (BASE_DIR / "sheet_error.log").write_text(str(exc), encoding="utf-8")
            schedule_sheet_sync()
        return redirect(url_for("success"))

    return render_template("index.html", **index_context({}))


@app.route("/api/employee-lookup", methods=["POST"])
def employee_lookup():
    started = time.time()
    empty = {"ok": True, "employees": []}

    def _finish(payload, status=200):
        elapsed = time.time() - started
        if elapsed < LOOKUP_MIN_MS:
            time.sleep(LOOKUP_MIN_MS - elapsed)
        return jsonify(payload), status

    if not csrf_is_valid():
        return _finish({"ok": False, "error": "csrf", "employees": []}, 403)

    if user_store.employee_pin_required():
        return _finish(empty)

    if not lookup_session_is_ready():
        return _finish({"ok": False, "error": "session", "employees": []}, 403)

    payload = request.get_json(silent=True) or {}
    ticket = str(payload.get("lookup_ticket") or request.form.get("lookup_ticket") or "").strip()
    if not lookup_ticket_is_valid(ticket):
        return _finish({"ok": False, "error": "ticket", "employees": []}, 403)

    if lookup_is_limited(client_ip()):
        return _finish({"ok": False, "error": "rate_limited", "employees": []}, 429)

    fingerprint_id = parse_fingerprint_id(
        payload.get("fingerprint_id") or request.form.get("fingerprint_id") or ""
    )
    if not fingerprint_id:
        return _finish(empty)
    if lookup_fingerprint_is_limited(fingerprint_id):
        return _finish({"ok": False, "error": "rate_limited", "employees": []}, 429)

    employees = employees_for_fingerprint_lookup(fingerprint_id)
    if employees:
        # Cap how many successful identity reveals one IP can get per day.
        if lookup_hits_are_limited(client_ip()):
            return _finish({"ok": False, "error": "rate_limited", "employees": []}, 429)
    return _finish({"ok": True, "employees": employees})


@app.route("/success")
def success():
    return render_template("success.html")


def track_for_employee(employee: dict):
    identity = employee_identity(employee)
    status_filter = (request.args.get("status") or "All").strip()
    if status_filter not in {"Pending", "Approved", "Rejected", "All"}:
        status_filter = "All"
    type_filter = (request.args.get("type") or "").strip()
    rows = []
    request_types = []
    leave_balance = None
    excuse_balance = None
    kpi_history = []
    try:
        all_rows = lookup_by_fingerprint(employee["fingerprint"], employee["name"])
        leave_balance = leave_balance_summary(employee["name"], employee["fingerprint"], all_rows)
        excuse_balance = personal_excuse_balance_summary(employee["name"], employee["fingerprint"], all_rows)
        kpi_history = kpi_history_for_employee(employee)
        request_types = sorted({
            str(row.get("Request Type") or "").strip() for row in all_rows if row.get("Request Type")
        })
        rows = all_rows
        if status_filter != "All":
            rows = [row for row in rows if (row.get("Status") or "Pending") == status_filter]
        if type_filter:
            rows = [row for row in rows if (row.get("Request Type") or "") == type_filter]
    except Exception as exc:
        (BASE_DIR / "sheet_error.log").write_text(str(exc), encoding="utf-8")
        flash("Could not load requests. Please try again.", "error")
    return render_template(
        "track.html",
        employee_identity=identity,
        rows=rows,
        fingerprint_id=identity["fingerprint"],
        track_name=identity["name"],
        track_department=identity["department"],
        track_team=identity["team"],
        track_device=identity["device"],
        status_filter=status_filter,
        type_filter=type_filter,
        request_types=request_types,
        leave_balance=leave_balance,
        excuse_balance=excuse_balance,
        kpi_history=kpi_history,
        departments=all_departments(),
        teams_by_department=teams_for_form(),
        statuses=["Pending", "Approved", "Rejected", "All"],
    )


@app.route("/track", methods=["GET", "POST"])
@limit_route("8 per 5 minutes")
def track():
    employee = current_employee()
    if employee and not employee.get("has_pin"):
        return employee_pin_setup_redirect("track")
    if employee:
        return track_for_employee(employee)
    if user_store.employee_pin_required():
        return employee_login_redirect("track")
    mark_form_opened()
    rows = None
    fingerprint_id = ""
    track_name = ""
    track_department = ""
    track_team = ""
    track_device = ""
    status_filter = "All"
    type_filter = ""
    request_types = []
    leave_balance = None
    excuse_balance = None
    kpi_history = []
    track_context = {
        "departments": all_departments(),
        "teams_by_department": teams_for_form(),
        "statuses": ["Pending", "Approved", "Rejected", "All"],
    }

    if request.method == "POST":
        if not csrf_is_valid():
            flash("The form expired. Please refresh and try again.", "error")
            return render_template(
                "track.html",
                rows=None,
                fingerprint_id="",
                track_name="",
                track_department="",
                track_team="",
                track_device="",
                status_filter="All",
                type_filter="",
                request_types=[],
                leave_balance=None,
                excuse_balance=None,
                **track_context,
            )

        if enforce_turnstile(allow_session=True):
            return render_template(
                "track.html",
                rows=None,
                fingerprint_id=request.form.get("fingerprint_id", "").strip(),
                track_name=request.form.get("name", "").strip(),
                track_department=request.form.get("department", "").strip(),
                track_team=request.form.get("team", "").strip(),
                track_device=request.form.get("device", "").strip(),
                status_filter=request.form.get("status", "All").strip() or "All",
                type_filter=request.form.get("type", "").strip(),
                request_types=[],
                leave_balance=None,
                excuse_balance=None,
                **track_context,
            )

        fingerprint_id = request.form.get("fingerprint_id", "").strip()
        track_name = request.form.get("name", "").strip()
        track_department = request.form.get("department", "").strip()
        track_team = request.form.get("team", "").strip()
        track_device = request.form.get("device", "").strip()
        status_filter = request.form.get("status", "All").strip() or "All"
        type_filter = request.form.get("type", "").strip()
        if status_filter not in {"Pending", "Approved", "Rejected", "All"}:
            status_filter = "All"

        if not fingerprint_id:
            flash("Fingerprint number is required.", "error")
        else:
            parsed_fp = parse_fingerprint_id(fingerprint_id)
            if not parsed_fp:
                flash("Fingerprint number must be 1–10 digits only.", "error")
                fingerprint_id = ""
            else:
                fingerprint_id = parsed_fp
        if fingerprint_id and (not track_department or track_department not in department_maps()["values"]):
            flash("Please select a valid department.", "error")
        elif fingerprint_id:
            department_label = department_maps()["labels"].get(track_department, "")
            matched = user_store.match_employee(
                "",
                fingerprint_id,
                department_label,
                track_team,
                track_device,
            )
            if matched:
                track_name = matched["name"]
                track_team = matched.get("team") or ""
                track_device = matched.get("device") or ""
            if not track_name:
                flash("Could not find your name for this fingerprint and department.", "error")
            elif not user_store.is_english_person_name(track_name):
                flash("Name must be in English letters only.", "error")
            else:
                cache_key = f"{fingerprint_id}|{user_store.normalize_person_name(track_name)}"
                cached = TRACK_CACHE.get(cache_key)
                cache_fresh = bool(cached and time.time() - cached["at"] < TRACK_CACHE_SECONDS)
                if not cache_fresh and track_is_limited(client_ip()):
                    flash("Too many searches. Please wait 5 minutes and try again.", "error")
                    return render_template(
                        "track.html",
                        rows=None,
                        fingerprint_id=fingerprint_id,
                        track_name=track_name,
                        track_department=track_department,
                        track_team=track_team,
                        track_device=track_device,
                        status_filter=status_filter,
                        type_filter=type_filter,
                        request_types=[],
                        leave_balance=None,
                        excuse_balance=None,
                        **track_context,
                    )
                try:
                    all_rows = lookup_by_fingerprint(fingerprint_id, track_name)
                    leave_balance = leave_balance_summary(track_name, fingerprint_id, all_rows)
                    excuse_balance = personal_excuse_balance_summary(track_name, fingerprint_id, all_rows)
                    kpi_history = kpi_history_for_employee(matched)
                    if not all_rows:
                        if leave_balance or excuse_balance or kpi_history:
                            rows = []
                        else:
                            flash("No requests found for this name and fingerprint.", "error")
                            rows = None
                    else:
                        request_types = sorted({
                            str(row.get("Request Type") or "").strip()
                            for row in all_rows
                            if row.get("Request Type")
                        })
                        rows = all_rows
                        if status_filter != "All":
                            rows = [row for row in rows if (row.get("Status") or "Pending") == status_filter]
                        if type_filter:
                            rows = [row for row in rows if (row.get("Request Type") or "") == type_filter]
                except Exception as exc:
                    (BASE_DIR / "sheet_error.log").write_text(str(exc), encoding="utf-8")
                    flash("Could not load requests. Please try again.", "error")
                    rows = None
                    leave_balance = None
                    excuse_balance = None
                    kpi_history = []

    return render_template(
        "track.html",
        rows=rows,
        fingerprint_id=fingerprint_id,
        track_name=track_name,
        track_department=track_department,
        track_team=track_team,
        track_device=track_device,
        status_filter=status_filter,
        type_filter=type_filter,
        request_types=request_types,
        leave_balance=leave_balance,
        excuse_balance=excuse_balance,
        kpi_history=kpi_history,
        **track_context,
    )


@app.route(MANAGER_LOGIN_PATH, methods=["GET", "POST"])
@limit_route("10 per 5 minutes")
def login():
    if session.get("manager"):
        return redirect(url_for("dashboard"))

    if request.method == "POST":
        if not csrf_is_valid():
            flash("The form expired. Please refresh and try again.", "error")
            return render_template("login.html")

        if enforce_turnstile(allow_session=False):
            return render_template("login.html")

        ip = client_ip()
        if login_is_locked(ip):
            write_login_audit(username=request.form.get("username", ""), success=False, reason="locked")
            flash("Too many login attempts. Please wait 5 minutes and try again.", "error")
            return render_template("login.html")

        username = request.form.get("username", "").strip().lower()
        password = request.form.get("password", "")
        manager = get_managers().get(username)
        if manager:
            if not password_matches(manager.get("password", ""), password):
                manager = None
        else:
            stored = user_store.find_user(username)
            if stored and password_matches(stored.get("password_hash", ""), password):
                manager = stored
            else:
                manager = None
        if not manager:
            record_login_failure(ip)
            write_login_audit(username=username, success=False, reason="invalid_credentials")
            flash("Invalid username or password.", "error")
            return render_template("login.html")

        clear_login_failures(ip)
        write_login_audit(username=username, success=True, reason="ok")
        session.clear()
        session.permanent = True
        session["csrf_token"] = secrets.token_hex(32)
        session["manager"] = {
            "username": username,
            "name": manager["name"],
            "department": manager["department"],
            "role": manager.get("role") or ("hr" if manager["department"] == "ALL" else "department"),
            "team": manager.get("team") or "",
        }
        return redirect(url_for("dashboard"))

    return render_template("login.html")


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


def employee_login_context(form=None) -> dict:
    return {
        "departments": all_departments(),
        "teams_by_department": teams_for_form(),
        "form": form or {},
        "next_endpoint": (request.values.get("next") or "index"),
        "default_employee_pin": user_store.DEFAULT_EMPLOYEE_PIN,
    }


@app.route("/employee/login", methods=["GET", "POST"])
@limit_route("10 per 5 minutes")
def employee_login():
    next_endpoint = request.values.get("next") or "index"
    if next_endpoint not in EMPLOYEE_LOGIN_NEXT:
        next_endpoint = "index"
    if request.method == "GET" and current_employee():
        return redirect(url_for(next_endpoint))
    if request.method == "POST":
        if not csrf_is_valid():
            flash("The form expired. Please refresh and try again.", "error")
            return render_template("employee_login.html", **employee_login_context(request.form))
        if enforce_turnstile(allow_session=True):
            return render_template("employee_login.html", **employee_login_context(request.form))
        department_value = request.form.get("department", "").strip()
        department_label = department_maps()["labels"].get(department_value, "")
        pin = request.form.get("pin", "").strip()
        if not department_label:
            flash("Please select your department.", "error")
            return render_template("employee_login.html", **employee_login_context(request.form))
        if not user_store.pin_is_valid_format(pin):
            flash(f"PIN must be {user_store.EMPLOYEE_PIN_LENGTH} digits.", "error")
            return render_template("employee_login.html", **employee_login_context(request.form))
        result = user_store.authenticate_employee(
            parse_fingerprint_id(request.form.get("fingerprint_id", "")) or "",
            department_label,
            request.form.get("team", "").strip(),
            pin,
        )
        employee = result.get("employee")
        if not employee:
            if result.get("error") == "locked":
                minutes = max(1, (int(result.get("locked_seconds") or 0) + 59) // 60)
                flash(f"Too many wrong attempts. Try again in {minutes} minutes or ask HR to reset your PIN.", "error")
            elif result.get("error") == "ambiguous":
                flash("Please choose your team, then try again.", "error")
            else:
                flash("Fingerprint, department, team, or PIN is incorrect.", "error")
            return render_template("employee_login.html", **employee_login_context(request.form))
        target = employee_pin_setup_redirect(next_endpoint) if not employee.get("has_pin") else redirect(url_for(next_endpoint))
        return set_employee_cookie(target, employee)
    return render_template("employee_login.html", **employee_login_context())


@app.route("/employee/logout")
def employee_logout():
    return clear_employee_cookie(redirect(url_for("employee_login")))


@app.route("/employee/pin", methods=["GET", "POST"])
@limit_route("10 per 5 minutes")
def employee_change_pin():
    next_endpoint = request.values.get("next") or "index"
    if next_endpoint not in EMPLOYEE_LOGIN_NEXT:
        next_endpoint = "index"
    employee = current_employee()
    if not employee:
        return employee_login_redirect(next_endpoint)
    setup = not employee.get("has_pin")
    if request.method == "POST":
        if not csrf_is_valid():
            flash("The form expired. Please refresh and try again.", "error")
            return redirect(url_for("employee_change_pin", next=next_endpoint))
        current_pin = user_store.DEFAULT_EMPLOYEE_PIN if setup else request.form.get("current_pin", "").strip()
        new_pin = request.form.get("new_pin", "").strip()
        confirm_pin = request.form.get("confirm_pin", "").strip()
        locked = 0 if setup else user_store.employee_pin_locked_seconds(employee["fingerprint"])
        if locked:
            flash(f"Too many wrong attempts. Try again in {max(1, (locked + 59) // 60)} minutes.", "error")
        elif not setup and not user_store.verify_employee_pin(employee["id"], current_pin):
            user_store.record_employee_pin_failure(employee["fingerprint"])
            flash("Current PIN is incorrect.", "error")
        elif not user_store.pin_is_valid_format(new_pin):
            flash(f"New PIN must be {user_store.EMPLOYEE_PIN_LENGTH} digits.", "error")
        elif new_pin != confirm_pin:
            flash("New PIN and confirmation do not match.", "error")
        elif new_pin == current_pin:
            flash("Choose a PIN different from the current one.", "error")
        elif user_store.pin_is_too_simple(new_pin):
            flash("This PIN is too easy to guess (like 1111 or 1234). Choose another one.", "error")
        else:
            user_store.set_employee_pin(employee["id"], new_pin)
            user_store.clear_employee_pin_failures(employee["fingerprint"])
            refreshed = user_store.find_employee_by_id(employee["id"])
            if setup:
                flash("Your PIN is saved. Use it next time you sign in.", "success")
            else:
                flash("Your PIN was changed. Other devices will need to sign in again.", "success")
            return set_employee_cookie(redirect(url_for(next_endpoint)), refreshed)
        return redirect(url_for("employee_change_pin", next=next_endpoint))
    return render_template("employee_pin.html", employee=employee, setup=setup, next_endpoint=next_endpoint)


def remote_work_days_summary(rows: list, date_from: str = "", date_to: str = "") -> dict:
    """Unique approved remote + annual vacation days per employee (overlaps once)."""
    if not date_from and not date_to:
        start = cycle_start_for(datetime.now())
        end = cycle_end_for(start)
        date_from = start.strftime("%Y-%m-%d")
        date_to = end.strftime("%Y-%m-%d")
    elif date_from and not date_to:
        date_to = date_from
    elif date_to and not date_from:
        date_from = date_to

    by_person = {}
    for row in rows or []:
        status = str(row.get("Status") or "Pending").strip().lower()
        if status != "approved":
            continue
        request_type = str(row.get("Request Type") or "").strip().lower()
        if request_type == "work remotely":
            bucket = "remote"
        elif request_type == "annual vacation":
            bucket = "vacation"
        else:
            continue
        fingerprint = normalize_fingerprint(row.get("Fingerprint Number"))
        if not fingerprint:
            continue
        days = set()
        for day in attendance.request_days(
            str(row.get("From Date") or ""),
            str(row.get("To Date") or ""),
            request_type,
        ):
            if date_from and day < date_from:
                continue
            if date_to and day > date_to:
                continue
            days.add(day)
        if not days:
            continue
        key = (fingerprint, str(row.get("Device") or "").strip().lower())
        item = by_person.get(key)
        if not item:
            item = {
                "name": str(row.get("Name") or "").strip() or fingerprint,
                "fingerprint": fingerprint,
                "device": str(row.get("Device") or "").strip(),
                "department": str(row.get("Department") or "").strip(),
                "team": str(row.get("Team") or "").strip(),
                "remote_days": set(),
                "remote_requests": 0,
                "vacation_days": set(),
                "vacation_requests": 0,
            }
            by_person[key] = item
        if bucket == "remote":
            item["remote_days"].update(days)
            item["remote_requests"] += 1
        else:
            item["vacation_days"].update(days)
            item["vacation_requests"] += 1
        if not item["name"] and row.get("Name"):
            item["name"] = str(row.get("Name")).strip()

    summary = []
    for item in by_person.values():
        remote_count = len(item["remote_days"])
        vacation_count = len(item["vacation_days"])
        summary.append({
            "name": item["name"],
            "fingerprint": item["fingerprint"],
            "device": item["device"],
            "department": item["department"],
            "team": item["team"],
            "days": remote_count,
            "requests": item["remote_requests"],
            "vacation_days": vacation_count,
            "vacation_requests": item["vacation_requests"],
        })
    summary.sort(
        key=lambda row: (
            -(row["days"] + row["vacation_days"]),
            -row["days"],
            -row["vacation_days"],
            row["name"].lower(),
            row["fingerprint"],
        )
    )
    return {
        "date_from": date_from,
        "date_to": date_to,
        "total_people": len(summary),
        "total_days": sum(item["days"] for item in summary),
        "total_vacation_days": sum(item["vacation_days"] for item in summary),
        "people": summary,
    }


@app.route("/dashboard")
@login_required
def dashboard():
    manager = session["manager"]
    status_filter = request.args.get("status", "Pending")
    if status_filter not in {"Pending", "Approved", "Rejected", "Refund", "All"}:
        status_filter = "Pending"
    search_query = request.args.get("q", "").strip()
    type_filter = request.args.get("type", "").strip()
    date_from = request.args.get("from", "").strip()
    date_to = request.args.get("to", "").strip()
    department_filter = request.args.get("dept", "").strip() if is_hr(manager) else ""
    team_filter = request.args.get("team", "").strip() if manager_role(manager) == "department" else ""
    if len(date_from) != 10:
        date_from = ""
    if len(date_to) != 10:
        date_to = ""
    try:
        rows = list_requests(manager["department"])
        rows = filter_visible_rows(manager, rows)
    except Exception as exc:
        (BASE_DIR / "sheet_error.log").write_text(str(exc), encoding="utf-8")
        rows = []
        flash("Could not load requests from the database.", "error")

    request_types = sorted({
        str(row.get("Request Type") or "").strip()
        for row in rows
        if row.get("Request Type")
    })
    department_options = []
    team_options = []
    if is_hr(manager):
        department_options = unique_labels(
            [item["label"] for item in all_departments(active_only=False)],
            [row.get("Department") for row in rows],
            [department_filter],
        )
        department_filter = next(
            (item for item in department_options if item.lower() == department_filter.lower()),
            department_filter,
        ) if department_filter else ""
    elif manager_role(manager) == "department":
        configured = user_store.teams_by_department().get(manager.get("department") or "", [])
        team_options = unique_labels(
            [item["value"] for item in configured],
            [row.get("Team") for row in rows],
            [team_filter],
        )
        team_filter = next(
            (item for item in team_options if item.lower() == team_filter.lower()),
            team_filter,
        ) if team_filter else ""

    if department_filter:
        rows = [
            row for row in rows
            if str(row.get("Department") or "").strip().lower() == department_filter.lower()
        ]
    if team_filter:
        rows = [
            row for row in rows
            if str(row.get("Team") or "").strip().lower() == team_filter.lower()
        ]

    # Summary ignores status/type table chips so managers always see remote totals.
    summary_rows = list(rows)
    if date_from or date_to:
        summary_rows = [row for row in summary_rows if row_matches_date_range(row, date_from, date_to)]
    if search_query:
        needle = search_query.lower()
        summary_rows = [
            row for row in summary_rows
            if needle in " ".join([
                str(row.get("Name") or ""),
                str(row.get("Fingerprint Number") or ""),
                str(row.get("Device") or ""),
                str(row.get("Department") or ""),
                str(row.get("Team") or ""),
                str(row.get("Request Type") or ""),
                str(row.get("Notes") or ""),
                str(row.get("Rejection Reason") or ""),
            ]).lower()
        ]
    remote_summary = remote_work_days_summary(summary_rows, date_from, date_to)

    if status_filter == "Refund":
        rows = [row for row in rows if request_is_refund(row)]
    else:
        rows = [row for row in rows if not request_is_refund(row)]
        if status_filter and status_filter != "All":
            rows = [row for row in rows if (row.get("Status") or "Pending") == status_filter]
    if type_filter:
        rows = [row for row in rows if (row.get("Request Type") or "") == type_filter]
    if date_from or date_to:
        rows = [row for row in rows if row_matches_date_range(row, date_from, date_to)]
    if search_query:
        needle = search_query.lower()
        rows = [
            row for row in rows
            if needle in " ".join([
                str(row.get("Name") or ""),
                str(row.get("Fingerprint Number") or ""),
                str(row.get("Device") or ""),
                str(row.get("Department") or ""),
                str(row.get("Team") or ""),
                str(row.get("Request Type") or ""),
                str(row.get("Notes") or ""),
                str(row.get("Rejection Reason") or ""),
            ]).lower()
        ]

    return render_template(
        "dashboard.html",
        manager=manager,
        rows=rows,
        remote_summary=remote_summary,
        status_filter=status_filter,
        search_query=search_query,
        type_filter=type_filter,
        department_filter=department_filter,
        team_filter=team_filter,
        department_options=department_options,
        team_options=team_options,
        date_from=date_from,
        date_to=date_to,
        request_types=request_types,
        statuses=["Pending", "Approved", "Rejected", "Refund", "All"],
    )


def check_sheet_bridge() -> dict:
    result = {
        "ok": False,
        "webhook_configured": bool(webhook_url()),
        "secret_configured": bool(sheet_secret()),
        "auth_ok": False,
        "version_ok": False,
        "list_ok": False,
        "message": "",
        "raw": "",
    }
    if not result["webhook_configured"]:
        result["message"] = "GOOGLE_SHEET_WEBHOOK is missing in .env"
        return result
    if not result["secret_configured"]:
        result["message"] = "SHEET_SECRET is missing in .env"
        return result
    try:
        bad = SHEET_SESSION.post(
            webhook_url(),
            json={"secret": "__wrong__", "action": "ping"},
            timeout=(8, 45),
        )
        bad_text = (bad.text or "").strip()
        result["raw"] = bad_text[:180]
        if "unauthorized" not in bad_text:
            result["message"] = (
                "Web App URL is still on an OLD script (wrong secret still returns ok). "
                "Create a New deployment and put the NEW URL in GOOGLE_SHEET_WEBHOOK."
            )
            return result
        result["auth_ok"] = True
        ping = sheet_api({"action": "ping"})
        result["version_ok"] = bool(ping.get("ping") and ping.get("version") == SHEET_SCRIPT_VERSION)
        if not result["version_ok"]:
            result["message"] = "Script deployed but version mismatch. Paste google_sheet_script.gs and redeploy (Manage deployments → Edit → New version)."
            return result
        listing = sheet_api({"action": "list", "department": "ALL"})
        result["list_ok"] = "rows" in listing
        if not result["list_ok"]:
            result["message"] = "List action did not return rows."
            return result
        # Prove create actually writes a row.
        probe_id = "PROBE" + uuid.uuid4().hex[:8].upper()
        probe = {
            "action": "create",
            "request_id": probe_id,
            "submitted_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "fingerprint_id": "0",
            "device": "F8",
            "name": "Sheet Probe",
            "department": "Web",
            "team": "",
            "request_type": "Work Remotely",
            "request_date": datetime.now().strftime("%Y-%m-%d"),
            "start_date": datetime.now().strftime("%Y-%m-%d"),
            "end_date": datetime.now().strftime("%Y-%m-%d"),
            "notes": "probe-delete-me",
            "status": "Pending",
        }
        created = sheet_api(probe)
        if "duplicate" not in created and not created.get("conflict") and not created.get("saturday_month"):
            result["message"] = "Create action did not return a valid create response."
            return result
        listed = sheet_api({"action": "list", "department": "ALL"})
        found = [
            row for row in (listed.get("rows") or [])
            if str(row.get("Request ID") or "") == probe_id
        ]
        if not found:
            result["message"] = (
                "Create returned OK but the row was not found in the Sheet. "
                "Re-paste google_sheet_MINIMAL.gs / google_sheet_script.gs and New deployment."
            )
            return result
        try:
            sheet_api({"action": "delete_by_notes", "notes_contains": "probe-delete-me"})
        except Exception:
            pass
        result["ok"] = True
        result["create_ok"] = True
        result["message"] = "Google Sheet bridge is healthy (auth + list + create verified)."
        result["raw"] = str(ping)[:180]
    except Exception as exc:
        result["message"] = str(exc)
        result["raw"] = str(exc)[:180]
    return result


@app.route("/dashboard/sheet-health", methods=["GET", "POST"])
@hr_required
def sheet_health():
    health = check_sheet_bridge()
    if request.method == "POST":
        if not csrf_is_valid():
            flash("The form expired. Please refresh and try again.", "error")
        elif health.get("ok"):
            flash("Sheet bridge OK: " + health.get("message", ""), "success")
        else:
            flash("Sheet bridge FAIL: " + health.get("message", ""), "error")
        return redirect(url_for("dashboard"))
    return {
        "ok": health.get("ok"),
        "message": health.get("message"),
        "auth_ok": health.get("auth_ok"),
        "version_ok": health.get("version_ok"),
        "list_ok": health.get("list_ok"),
    }


@app.route("/dashboard/resync-sheet", methods=["POST"])
@hr_required
def resync_sheet_requests():
    if not csrf_is_valid():
        flash("The form expired. Please refresh and try again.", "error")
        return redirect(url_for("dashboard"))
    health = check_sheet_bridge()
    if not health.get("ok"):
        flash("Sheet bridge FAIL: " + health.get("message", ""), "error")
        return redirect(url_for("dashboard"))
    queued = user_store.requeue_form_requests_for_sheet_sync(2)
    synced = flush_sheet_sync(40)
    flash(
        f"Queued {queued} request(s). Synced {synced} to Google Sheet now.",
        "success",
    )
    unsynced = user_store.unsynced_form_requests(10)
    if unsynced["total"]:
        details = "; ".join(
            f"{row.get('name')} – {row.get('request_type')} {row.get('start_date') or row.get('request_date')} "
            f"({row.get('sync_status')}: {row.get('sync_error') or 'waiting'})"
            for row in unsynced["rows"]
        )
        flash(f"{unsynced['total']} request(s) are NOT in the sheet: {details}", "error")
    return redirect(url_for("dashboard"))


@app.route("/dashboard/purge-spam", methods=["POST"])
@hr_required
def purge_spam_requests():
    if not csrf_is_valid():
        flash("The form expired. Please refresh and try again.", "error")
        return redirect(url_for("dashboard"))
    deleted = purge_spam_form_requests()
    ROWS_CACHE.clear()
    TRACK_CACHE.clear()
    try:
        sheet_api({
            "action": "delete_by_notes",
            "notes_contains": "hacking beeeeee",
        })
    except Exception as exc:
        (BASE_DIR / "sheet_error.log").write_text(str(exc), encoding="utf-8")
        flash(
            f"Removed {deleted} local spam request(s). Update Google Apps Script to delete sheet rows, or delete them manually in Sheets (filter Notes).",
            "error",
        )
        return redirect(url_for("dashboard"))
    flash(f"Removed {deleted} spam request(s) from the database and asked Google Sheet to delete matching rows.", "success")
    return redirect(url_for("dashboard"))


@app.route("/dashboard/status", methods=["POST"])
@login_required
def update_status():
    manager = session["manager"]
    if not csrf_is_valid():
        flash("The form expired. Please refresh and try again.", "error")
        return redirect(url_for("dashboard"))

    status = request.form.get("status", "").strip()
    selected = request.form.getlist("selected")
    request_id = request.form.get("request_id", "").strip()
    department = request.form.get("department", "").strip() or manager["department"]

    items = []
    if selected:
        for value in selected:
            request_id_value, _, dept_value = value.partition("||")
            if request_id_value:
                items.append({
                    "request_id": request_id_value.strip(),
                    "department": dept_value.strip() or department,
                })
    elif request_id:
        items.append({"request_id": request_id, "department": department})

    if status not in {"Approved", "Rejected"} or not items:
        flash("Select at least one request first.", "error")
        return redirect(url_for("dashboard", **dashboard_redirect_args()))

    reason = request.form.get("rejection_reason", "").strip()
    if status == "Rejected":
        if not reason:
            flash("Please enter a rejection reason.", "error")
            return redirect(url_for("dashboard", **dashboard_redirect_args()))
        reason = reason[:300]
    else:
        reason = ""

    try:
        visible = filter_visible_rows(manager, list_requests(manager["department"]))
    except Exception as exc:
        (BASE_DIR / "sheet_error.log").write_text(str(exc), encoding="utf-8")
        flash("Could not verify the selected requests.", "error")
        return redirect(url_for("dashboard", **dashboard_redirect_args()))

    visible_by_id = {
        str(row.get("Request ID") or "").strip(): row
        for row in visible
        if row.get("Request ID")
    }
    authorized = []
    skipped_same = 0
    blocked_conflict = []
    for item in items:
        request_id_value = item["request_id"]
        row = visible_by_id.get(request_id_value)
        if not row or not can_review_row(manager, row):
            continue
        current_status = str(row.get("Status") or "Pending").strip()
        if current_status == status:
            skipped_same += 1
            continue
        if status == "Approved":
            conflict = check_create_conflicts(
                {
                    "fingerprint_id": row.get("Fingerprint Number"),
                    "device": row.get("Device"),
                    "request_type": row.get("Request Type"),
                    "start_date": row.get("From Date"),
                    "end_date": row.get("To Date"),
                    "punch_in_time": row.get("Punch In Time"),
                    "punch_out_time": row.get("Punch Out Time"),
                    "from_time": row.get("From Time"),
                    "to_time": row.get("To Time"),
                },
                conflict_source_rows(str(row.get("Fingerprint Number") or "")),
                exclude_request_ids={request_id_value},
            )
            if conflict.get("saturday_month") or conflict.get("duplicate") or conflict.get("conflict"):
                other = conflict_type_label(conflict.get("conflict_with") or "")
                who = str(row.get("Name") or request_id_value)
                this_type = str(row.get("Request Type") or "request")
                this_dates = f"{row.get('From Date') or ''}→{row.get('To Date') or ''}"
                if conflict.get("conflict_with"):
                    blocked_conflict.append(
                        f"{who}: {this_type} ({this_dates}) overlaps {other}"
                    )
                else:
                    blocked_conflict.append(f"{who}: {this_type} ({this_dates})")
                continue
            request_type = str(row.get("Request Type") or "").strip().lower()
            if request_type == attendance.LATE_EXCUSE_TYPE:
                exceed = personal_excuse_would_exceed(
                    str(row.get("Fingerprint Number") or ""),
                    str(row.get("From Time") or ""),
                    str(row.get("To Time") or ""),
                    str(row.get("From Date") or ""),
                    str(row.get("To Date") or ""),
                    exclude_request_ids={request_id_value},
                    name=str(row.get("Name") or ""),
                )
                if exceed:
                    who = str(row.get("Name") or request_id_value)
                    blocked_conflict.append(
                        f"{who}: Personal Excuse would exceed 4:00 allowance "
                        f"(used {attendance.format_hours(exceed['used'])}, "
                        f"remaining {attendance.format_hours(exceed['remaining'])})"
                    )
                    continue
        authorized.append({
            "request_id": request_id_value,
            "department": str(row.get("Department") or "").strip(),
        })

    if blocked_conflict:
        shown = "; ".join(blocked_conflict[:3])
        extra = f" (+{len(blocked_conflict) - 3} more)" if len(blocked_conflict) > 3 else ""
        flash(
            f"Could not approve because of overlapping requests. {shown}{extra}.",
            "error",
        )

    if not authorized:
        if skipped_same and not blocked_conflict:
            flash("Selected requests already have that status.", "error")
        elif not blocked_conflict:
            flash("You can only review requests assigned to you.", "error")
        return redirect(url_for("dashboard", **dashboard_redirect_args()))

    try:
        result = set_request_status(authorized, status, manager["name"], reason)
        flash(f"{len(authorized)} request(s) {status.lower()} successfully.", "success")
        if not result.get("sheet_ok", True):
            flash(
                "Saved in the system, but Google Sheet did not update. Check the Apps Script deployment / SHEET_SECRET.",
                "error",
            )
    except Exception as exc:
        (BASE_DIR / "sheet_error.log").write_text(str(exc), encoding="utf-8")
        flash("Could not update the request status.", "error")

    return redirect(url_for("dashboard", **dashboard_redirect_args()))


@app.route("/users", methods=["GET", "POST"])
@hr_required
def users_admin():
    maps = department_maps()
    if request.method == "POST":
        if not csrf_is_valid():
            flash("The form expired. Please refresh and try again.", "error")
            return redirect(url_for("users_admin"))

        username = request.form.get("username", "")
        name = request.form.get("name", "")
        department_value = request.form.get("department", "").strip()
        team = request.form.get("team", "")
        password = request.form.get("password", "")
        department_label = maps["labels"].get(department_value, "")
        errors = user_store.validate_new_user(
            username,
            name,
            department_label,
            team,
            password,
            maps["label_set"],
        )
        if errors:
            for error in errors:
                flash(error, "error")
        else:
            try:
                user_store.create_user(username, name, department_label, team, password)
                flash("Team leader added.", "success")
            except ValueError as exc:
                flash(str(exc), "error")
        return redirect(url_for("users_admin"))

    return render_template(
        "users.html",
        manager=session["manager"],
        users=user_store.list_users(),
        departments=maps["items"],
        custom_departments=user_store.list_custom_departments(active_only=False),
    )


@app.route("/users/department", methods=["POST"])
@hr_required
def users_department():
    if not csrf_is_valid():
        flash("The form expired. Please refresh and try again.", "error")
        return redirect(url_for("users_admin"))

    label = request.form.get("label", "")
    name = request.form.get("manager_name", "")
    username = request.form.get("manager_username", "")
    password = request.form.get("manager_password", "")
    errors = user_store.validate_new_department(label, name, username, password)
    if errors:
        for error in errors:
            flash(error, "error")
    else:
        try:
            created = user_store.create_department(label, name, username, password)
            invalidate_form_meta()
            if created.get("username"):
                if created.get("created_department"):
                    flash(
                        f"Department {created['label']} added. Manager login: {created['username']}",
                        "success",
                    )
                else:
                    flash(
                        f"Manager login added for {created['label']}: {created['username']}",
                        "success",
                    )
            else:
                flash(
                    f"Department {created['label']} added. It is managed by HR Admin until you assign a manager.",
                    "success",
                )
        except ValueError as exc:
            flash(str(exc), "error")
    return redirect(url_for("users_admin"))


IMPORT_HEADERS = ["role", "department", "team", "name", "username", "password"]
IMPORT_SAMPLE_ROWS = [
    ["department", "Web", "", "Mohamed", "web", "ChangeMe123"],
    ["team", "Web", "Ahmed team", "Ahmed", "ahmed", "ChangeMe123"],
    ["team", "Web", "Omar team", "Omar", "omar", "ChangeMe123"],
    ["department", "Marketing", "", "Sara", "marketing", "ChangeMe123"],
]
MAX_IMPORT_BYTES = 2_000_000
MAX_IMPORT_ROWS = 200
XLSX_NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}


def _xlsx_cell_ref(row: int, col: int) -> str:
    letters = ""
    while col:
        col, rem = divmod(col - 1, 26)
        letters = chr(65 + rem) + letters
    return f"{letters}{row}"


def _xlsx_sheet_xml(headers: list, rows: list, numeric_columns=()) -> str:
    numeric_columns = set(numeric_columns or ())
    xml_rows = []
    for row_index, values in enumerate([headers, *rows], start=1):
        cells = []
        for col_index, value in enumerate(values, start=1):
            ref = _xlsx_cell_ref(row_index, col_index)
            if (
                row_index > 1
                and col_index - 1 in numeric_columns
                and isinstance(value, (int, float))
                and not isinstance(value, bool)
            ):
                cells.append(f'<c r="{ref}"><v>{value}</v></c>')
                continue
            text = escape(str(value or ""))
            cells.append(f'<c r="{ref}" t="inlineStr"><is><t xml:space="preserve">{text}</t></is></c>')
        xml_rows.append(f'<row r="{row_index}">{"".join(cells)}</row>')
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f'<sheetData>{"".join(xml_rows)}</sheetData></worksheet>'
    )


def build_xlsx_workbook(sheets: list) -> bytes:
    if not sheets:
        raise ValueError("Workbook has no sheets.")
    overrides = []
    workbook_sheets = []
    rels = []
    parts = []
    for index, sheet in enumerate(sheets, start=1):
        name = escape(str(sheet["name"] or f"Sheet{index}")[:31])
        overrides.append(
            f'<Override PartName="/xl/worksheets/sheet{index}.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        )
        workbook_sheets.append(f'<sheet name="{name}" sheetId="{index}" r:id="rId{index}"/>')
        rels.append(
            f'<Relationship Id="rId{index}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            f'Target="worksheets/sheet{index}.xml"/>'
        )
        parts.append((
            f"xl/worksheets/sheet{index}.xml",
            _xlsx_sheet_xml(sheet["headers"], sheet["rows"], sheet.get("numeric_columns")),
        ))
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            f"{''.join(overrides)}</Types>"
        ))
        archive.writestr("_rels/.rels", (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
            "</Relationships>"
        ))
        archive.writestr("xl/workbook.xml", (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f'<sheets>{"".join(workbook_sheets)}</sheets></workbook>'
        ))
        archive.writestr("xl/_rels/workbook.xml.rels", (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            f"{''.join(rels)}</Relationships>"
        ))
        for path, xml in parts:
            archive.writestr(path, xml)
    return buffer.getvalue()


def build_xlsx_bytes(headers: list, rows: list) -> bytes:
    return build_xlsx_workbook([{"name": "People", "headers": headers, "rows": rows}])


def parse_xlsx_bytes(raw: bytes, max_rows: int = MAX_IMPORT_ROWS) -> list:
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        names = archive.namelist()
        shared = []
        if "xl/sharedStrings.xml" in names:
            root = ET.fromstring(archive.read("xl/sharedStrings.xml"))
            for item in root.findall("m:si", XLSX_NS):
                shared.append("".join((node.text or "") for node in item.findall(".//m:t", XLSX_NS)))
        sheet_name = next((name for name in names if name.startswith("xl/worksheets/sheet") and name.endswith(".xml")), None)
        if not sheet_name:
            raise ValueError("The Excel file has no worksheet.")
        sheet = ET.fromstring(archive.read(sheet_name))

    parsed_rows = []
    for row in sheet.findall("m:sheetData/m:row", XLSX_NS):
        values = {}
        for cell in row.findall("m:c", XLSX_NS):
            ref = cell.get("r") or ""
            col_letters = "".join(ch for ch in ref if ch.isalpha())
            col_index = 0
            for ch in col_letters:
                col_index = col_index * 26 + (ord(ch.upper()) - 64)
            col_index -= 1
            cell_type = cell.get("t")
            number = cell.find("m:v", XLSX_NS)
            inline = cell.find("m:is", XLSX_NS)
            if cell_type == "s" and number is not None and number.text:
                text = shared[int(number.text)]
            elif cell_type == "inlineStr" and inline is not None:
                text = "".join((node.text or "") for node in inline.findall(".//m:t", XLSX_NS))
            elif number is not None:
                text = number.text or ""
            else:
                text = ""
            values[col_index] = text
        if values:
            parsed_rows.append(values)
    if not parsed_rows:
        return []
    width = max(max(row) for row in parsed_rows) + 1
    headers = [str(parsed_rows[0].get(index, "")).strip().lower() for index in range(width)]
    rows = []
    for row in parsed_rows[1:]:
        rows.append({headers[index]: row.get(index, "") for index in range(width) if headers[index]})
        if len(rows) > max_rows:
            raise ValueError(f"Too many rows. Import up to {max_rows} at a time.")
    return rows


def parse_people_file(upload, max_rows: int = MAX_IMPORT_ROWS) -> list:
    filename = (upload.filename or "").lower()
    raw = upload.read(MAX_IMPORT_BYTES + 1)
    if len(raw) > MAX_IMPORT_BYTES:
        raise ValueError("File is too large. Keep it under 2 MB.")
    if filename.endswith(".xlsx"):
        try:
            return parse_xlsx_bytes(raw, max_rows=max_rows)
        except (zipfile.BadZipFile, ET.ParseError, KeyError, IndexError, ValueError) as exc:
            if isinstance(exc, ValueError) and str(exc):
                raise
            raise ValueError("Could not read the Excel file. Use the template or save as CSV UTF-8.") from exc
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError("Save the file as CSV UTF-8.") from exc
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        raise ValueError("The CSV has no header row.")
    rows = list(reader)
    if len(rows) > max_rows:
        raise ValueError(f"Too many rows. Import up to {max_rows} at a time.")
    return rows


@app.route("/users/template.xlsx")
@hr_required
def users_template():
    payload = build_xlsx_bytes(IMPORT_HEADERS, IMPORT_SAMPLE_ROWS)
    return Response(
        payload,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=be-people-template.xlsx"},
    )


@app.route("/users/import", methods=["POST"])
@hr_required
def users_import():
    if not csrf_is_valid():
        flash("The form expired. Please refresh and try again.", "error")
        return redirect(url_for("users_admin"))
    upload = request.files.get("sheet")
    if not upload or not upload.filename:
        flash("Choose an Excel file first.", "error")
        return redirect(url_for("users_admin"))
    try:
        rows = parse_people_file(upload)
        created, errors = user_store.import_people(rows)
    except ValueError as exc:
        flash(str(exc), "error")
        return redirect(url_for("users_admin"))
    total = created["managers"] + created["teams"]
    if total:
        flash(
            f"Imported {created['managers']} department manager(s) and {created['teams']} team leader(s).",
            "success",
        )
    elif not errors:
        flash("No rows found to import.", "error")
    for message in errors[:12]:
        flash(message, "error")
    if len(errors) > 12:
        flash(f"{len(errors) - 12} more row(s) failed.", "error")
    return redirect(url_for("users_admin"))


@app.route("/users/department/rename", methods=["POST"])
@hr_required
def users_department_rename():
    if not csrf_is_valid():
        flash("The form expired. Please refresh and try again.", "error")
        return redirect(url_for("users_admin"))
    try:
        dept_id = int(request.form.get("department_id", "0"))
    except ValueError:
        dept_id = 0
    try:
        label = user_store.rename_department(dept_id, request.form.get("label", ""))
        flash(f"Department renamed to {label}.", "success")
    except ValueError as exc:
        flash(str(exc), "error")
    return redirect(url_for("users_admin"))


@app.route("/users/edit", methods=["POST"])
@hr_required
def users_edit():
    if not csrf_is_valid():
        flash("The form expired. Please refresh and try again.", "error")
        return redirect(url_for("users_admin"))
    try:
        user_id = int(request.form.get("user_id", "0"))
    except ValueError:
        user_id = 0
    try:
        if user_store.update_person(user_id, request.form.get("name", ""), request.form.get("team")):
            flash("Details updated.", "success")
        else:
            flash("Could not update that account.", "error")
    except ValueError as exc:
        flash(str(exc), "error")
    return redirect(url_for("users_admin"))


@app.route("/users/bulk-edit", methods=["POST"])
@hr_required
def users_bulk_edit():
    if not csrf_is_valid():
        flash("The form expired. Please refresh and try again.", "error")
        return redirect(url_for("users_admin"))
    ids = request.form.getlist("user_id")
    names = request.form.getlist("name")
    teams = request.form.getlist("team")
    if not ids or len(ids) != len(names) or len(ids) != len(teams):
        flash("Could not save the people list. Refresh and try again.", "error")
        return redirect(url_for("users_admin"))
    updated = 0
    errors = []
    for index, raw_id in enumerate(ids):
        try:
            user_id = int(raw_id)
        except ValueError:
            continue
        try:
            if user_store.update_person(user_id, names[index], teams[index]):
                updated += 1
        except ValueError as exc:
            errors.append(str(exc))
    if updated:
        flash(f"Saved {updated} account{'s' if updated != 1 else ''}.", "success")
    elif not errors:
        flash("No account changes to save.", "error")
    for error in errors[:12]:
        flash(error, "error")
    return redirect(url_for("users_admin"))


@app.route("/users/departments/bulk-edit", methods=["POST"])
@hr_required
def users_departments_bulk_edit():
    if not csrf_is_valid():
        flash("The form expired. Please refresh and try again.", "error")
        return redirect(url_for("users_admin"))
    ids = request.form.getlist("department_id")
    labels = request.form.getlist("label")
    if not ids or len(ids) != len(labels):
        flash("Could not save the department list. Refresh and try again.", "error")
        return redirect(url_for("users_admin"))
    updated = 0
    errors = []
    for index, raw_id in enumerate(ids):
        try:
            dept_id = int(raw_id)
        except ValueError:
            continue
        try:
            user_store.rename_department(dept_id, labels[index])
            updated += 1
        except ValueError as exc:
            errors.append(str(exc))
    if updated:
        invalidate_form_meta()
        flash(f"Saved {updated} department{'s' if updated != 1 else ''}.", "success")
    elif not errors:
        flash("No department changes to save.", "error")
    for error in errors[:12]:
        flash(error, "error")
    return redirect(url_for("users_admin"))


@app.route("/users/department/toggle", methods=["POST"])
@hr_required
def users_department_toggle():
    if not csrf_is_valid():
        flash("The form expired. Please refresh and try again.", "error")
        return redirect(url_for("users_admin"))
    try:
        dept_id = int(request.form.get("department_id", "0"))
    except ValueError:
        dept_id = 0
    if user_store.toggle_department(dept_id):
        flash("Department status updated.", "success")
    else:
        flash("Could not update that department.", "error")
    return redirect(url_for("users_admin"))


@app.route("/users/password", methods=["POST"])
@hr_required
def users_password():
    if not csrf_is_valid():
        flash("The form expired. Please refresh and try again.", "error")
        return redirect(url_for("users_admin"))
    try:
        user_id = int(request.form.get("user_id", "0"))
    except ValueError:
        user_id = 0
    password = request.form.get("password", "")
    if len(password) < 8:
        flash("Password must be at least 8 characters.", "error")
    elif user_store.set_password(user_id, password):
        flash("Password updated.", "success")
    else:
        flash("Could not update that password.", "error")
    return redirect(url_for("users_admin"))


@app.route("/users/toggle", methods=["POST"])
@hr_required
def users_toggle():
    if not csrf_is_valid():
        flash("The form expired. Please refresh and try again.", "error")
        return redirect(url_for("users_admin"))
    try:
        user_id = int(request.form.get("user_id", "0"))
    except ValueError:
        user_id = 0
    if user_store.toggle_user(user_id):
        flash("Account status updated.", "success")
    else:
        flash("Could not update that account.", "error")
    return redirect(url_for("users_admin"))


@app.route("/users/delete", methods=["POST"])
@hr_required
def users_delete():
    if not csrf_is_valid():
        flash("The form expired. Please refresh and try again.", "error")
        return redirect(url_for("users_admin"))
    try:
        user_id = int(request.form.get("user_id", "0"))
    except ValueError:
        user_id = 0
    if user_store.delete_user(user_id):
        flash("Account deleted.", "success")
    else:
        flash("Could not delete that account.", "error")
    return redirect(url_for("users_admin"))


EMPLOYEE_HEADERS = ["name", "department", "fingerprint", "device", "team", "normal_rules"]
EMPLOYEE_SAMPLE_ROWS = [
    ["Ahmed Essam", "Web", "57", "F8", "", ""],
    ["Mohamed", "Sales", "57", "F9", "Team A", ""],
    ["Sara", "Sales", "88", "F9", "Nasr City 1", "1"],
]


def employees_admin_context() -> dict:
    departments = all_departments(active_only=False)
    teams_by_label = user_store.teams_by_department()
    return {
        "manager": session["manager"],
        "employees": user_store.list_employees(),
        "departments": departments,
        "devices": user_store.list_devices(),
        "teams_by_department": teams_by_label,
        "teams_for_department": {
            item["value"]: teams_by_label.get(item["label"], [])
            for item in departments
        },
        "leave_balance_visible": user_store.leave_balance_visible(),
        "default_leave_days": user_store.DEFAULT_LEAVE_DAYS,
        "sales_department_values": sales_department_values(),
        "employee_pin_required": user_store.employee_pin_required(),
        "employee_pin_counts": user_store.employee_pin_counts(),
        "default_employee_pin": user_store.DEFAULT_EMPLOYEE_PIN,
        "branch_manager_departments": [
            item["label"] for item in departments if attendance.is_sales_department(item["label"])
        ],
        "job_roles_by_department": {
            item["label"]: user_store.job_roles_for(item["label"])
            for item in departments
            if user_store.job_roles_for(item["label"])
        },
        "pending_employee_changes": [
            item
            for item in user_store.list_pending_employee_change_requests()
            if item.get("change_type") == user_store.EMPLOYEE_CHANGE_JOB_ROLE
        ],
    }


def count_annual_leave_used(request_rows: list, year: int | None = None) -> int:
    year = year or datetime.now().year
    year_start = f"{year}-01-01"
    year_end = f"{year}-12-31"
    used_days = set()
    for row in request_rows or []:
        status = str(row.get("Status") or "Pending").strip().lower()
        if status != "approved":
            continue
        request_type = str(row.get("Request Type") or "").strip().lower()
        if request_type != "annual vacation":
            continue
        for day in attendance.request_days(
            str(row.get("From Date") or ""),
            str(row.get("To Date") or ""),
            "annual vacation",
        ):
            if year_start <= day <= year_end:
                used_days.add(day)
    return len(used_days)


def count_personal_excuse_used_minutes(
    request_rows: list,
    cycle_start: str,
    cycle_end: str,
    *,
    statuses: set | None = None,
    exclude_request_ids: set | None = None,
) -> int:
    """Sum personal-excuse minutes in a payroll cycle.

    Each request counts once (its duration), not once per calendar day.
    Default statuses: approved only (for Track balance display).
    """
    allowed = {str(item).strip().lower() for item in (statuses or {"approved"})}
    excluded = {
        str(item or "").strip()
        for item in (exclude_request_ids or set())
        if str(item or "").strip()
    }
    total = 0
    for row in request_rows or []:
        request_id = str(row.get("Request ID") or row.get("request_id") or "").strip()
        if request_id and request_id in excluded:
            continue
        status = str(row.get("Status") or "Pending").strip().lower()
        if status not in allowed:
            continue
        request_type = str(row.get("Request Type") or row.get("request_type") or "").strip().lower()
        if request_type != attendance.LATE_EXCUSE_TYPE:
            continue
        duration = attendance.excuse_duration_minutes(
            str(row.get("From Time") or row.get("from_time") or ""),
            str(row.get("To Time") or row.get("to_time") or ""),
        )
        if not duration or duration <= 0:
            duration = 60
        days_in_cycle = [
            day
            for day in attendance.request_days(
                str(row.get("From Date") or row.get("start_date") or ""),
                str(row.get("To Date") or row.get("end_date") or ""),
                attendance.LATE_EXCUSE_TYPE,
            )
            if cycle_start <= day <= cycle_end
        ]
        if days_in_cycle:
            total += duration
    return total


def personal_excuse_would_exceed(
    fingerprint: str,
    from_time: str,
    to_time: str,
    start_date: str,
    end_date: str = "",
    *,
    exclude_request_ids: set | None = None,
    name: str = "",
) -> dict | None:
    """Return exceed info if this excuse would go over the monthly 4-hour allowance."""
    duration = attendance.excuse_duration_minutes(from_time, to_time)
    if not duration or duration <= 0:
        return None
    if duration > attendance.MONTHLY_LATE_ALLOWANCE_MINUTES:
        return {
            "duration": duration,
            "used": 0,
            "remaining": 0,
            "entitlement": attendance.MONTHLY_LATE_ALLOWANCE_MINUTES,
        }
    day = (start_date or "")[:10]
    if not day:
        return None
    try:
        day_dt = datetime.strptime(day, "%Y-%m-%d")
    except ValueError:
        return None
    cycle_start = cycle_start_for(day_dt)
    cycle_end = cycle_end_for(cycle_start)
    cycle_start_str = cycle_start.strftime("%Y-%m-%d")
    cycle_end_str = cycle_end.strftime("%Y-%m-%d")
    if not (cycle_start_str <= day <= cycle_end_str):
        # Multi-day shouldn't happen for excuses; still guard.
        pass
    try:
        rows = lookup_by_fingerprint(fingerprint, name) if name else conflict_source_rows(fingerprint)
    except Exception:
        rows = conflict_source_rows(fingerprint)
    used = count_personal_excuse_used_minutes(
        rows or [],
        cycle_start_str,
        cycle_end_str,
        statuses={"approved", "pending"},
        exclude_request_ids=exclude_request_ids,
    )
    entitlement = attendance.MONTHLY_LATE_ALLOWANCE_MINUTES
    remaining = max(0, entitlement - used)
    if duration > remaining:
        return {
            "duration": duration,
            "used": used,
            "remaining": remaining,
            "entitlement": entitlement,
            "cycle_label": f"{cycle_start.strftime('%d %b')} – {cycle_end.strftime('%d %b %Y')}",
        }
    return None


def personal_excuse_balance_summary(name: str, fingerprint: str, request_rows: list | None = None) -> dict | None:
    people = user_store.find_employees_by_person(name, fingerprint)
    if not people:
        return None
    now = datetime.now()
    cycle_start = cycle_start_for(now)
    cycle_end = cycle_end_for(cycle_start)
    cycle_start_str = cycle_start.strftime("%Y-%m-%d")
    cycle_end_str = cycle_end.strftime("%Y-%m-%d")
    rows = request_rows
    if rows is None:
        try:
            rows = lookup_by_fingerprint(fingerprint, name)
        except Exception:
            rows = user_store.lookup_form_request_sheet_rows(fingerprint, name)
    entitlement = attendance.MONTHLY_LATE_ALLOWANCE_MINUTES
    used = count_personal_excuse_used_minutes(rows or [], cycle_start_str, cycle_end_str)
    remaining = max(0, entitlement - used)
    return {
        "cycle_label": f"{cycle_start.strftime('%d %b')} – {cycle_end.strftime('%d %b %Y')}",
        "entitlement": attendance.format_hours(entitlement),
        "used": attendance.format_hours(used),
        "remaining": attendance.format_hours(remaining),
    }


def leave_balance_summary(name: str, fingerprint: str, request_rows: list | None = None) -> dict | None:
    if not user_store.leave_balance_visible():
        return None
    people = user_store.find_employees_by_person(name, fingerprint)
    if not people:
        return None
    employee = people[0]
    year = datetime.now().year
    rows = request_rows
    if rows is None:
        try:
            rows = lookup_by_fingerprint(fingerprint, name)
        except Exception:
            rows = user_store.lookup_form_request_sheet_rows(fingerprint, name)
    entitlement = user_store.normalize_leave_days(employee.get("leave_days"))
    used = count_annual_leave_used(rows or [], year)
    remaining = entitlement - used
    return {
        "name": employee.get("name") or name,
        "year": year,
        "entitlement": entitlement,
        "used": used,
        "remaining": remaining,
    }


def employee_department_maps() -> dict:
    departments = all_departments(active_only=False)
    return {
        "items": departments,
        "labels": {item["value"]: item["label"] for item in departments},
        "label_set": {item["label"] for item in departments},
    }


def save_employees_bulk_from_form() -> tuple[int, list]:
    maps = employee_department_maps()
    ids = request.form.getlist("employee_id")
    names = request.form.getlist("name")
    departments = request.form.getlist("department")
    fingerprints = request.form.getlist("fingerprint")
    devices = request.form.getlist("device")
    teams = request.form.getlist("team")
    leave_days_list = request.form.getlist("leave_days")
    normal_rules_list = request.form.getlist("normal_rules")
    work_modes = request.form.getlist("work_mode")
    birthdays = request.form.getlist("birthday")
    if len(work_modes) != len(ids):
        work_modes = [user_store.WORK_MODE_OFFICE] * len(ids)
    lengths = [
        len(ids),
        len(names),
        len(departments),
        len(fingerprints),
        len(devices),
        len(teams),
        len(leave_days_list),
        len(normal_rules_list),
        len(work_modes),
        len(birthdays),
    ]
    if not ids or len(set(lengths)) != 1:
        return 0, ["Could not save the employee list. Refresh and try again."]
    errors = []
    pending = []
    seen = {}
    for index, raw_id in enumerate(ids):
        try:
            employee_id = int(raw_id)
        except ValueError:
            continue
        name = names[index]
        department_value = (departments[index] or "").strip()
        fingerprint = fingerprints[index]
        device = devices[index]
        team = teams[index]
        leave_days = leave_days_list[index]
        normal_rules = normal_rules_list[index]
        work_mode = user_store.normalize_work_mode(work_modes[index])
        birthday = birthdays[index]
        birthday_issue = user_store.birthday_error(birthday)
        if work_mode == user_store.WORK_MODE_REMOTE:
            device = user_store.REMOTE_DEVICE
        department_label = maps["labels"].get(department_value, department_value)
        if not attendance.is_sales_department(department_label):
            normal_rules = "0"
        issues = user_store.validate_employee(
            name,
            department_label,
            fingerprint,
            device,
            maps["label_set"],
            employee_id,
            team,
        )
        if birthday_issue:
            issues = list(issues) + [birthday_issue]
        key = (
            user_store.normalize_device(device),
            user_store.normalize_fingerprint_id(fingerprint),
        )
        if key[0] and key[1]:
            if key in seen:
                issues = list(issues) + [
                    f"Fingerprint {key[1]} on {key[0]} is used twice in this list."
                ]
            else:
                seen[key] = employee_id
        if issues:
            errors.append(f"{(name or 'Employee').strip()}: " + " ".join(issues))
            continue
        pending.append(
            (
                employee_id,
                name,
                department_label,
                fingerprint,
                device,
                team,
                leave_days,
                normal_rules,
                work_mode,
                birthday,
            )
        )
    updated = 0
    for (
        employee_id,
        name,
        department_label,
        fingerprint,
        device,
        team,
        leave_days,
        normal_rules,
        work_mode,
        birthday,
    ) in pending:
        try:
            if user_store.update_employee(
                employee_id,
                name,
                department_label,
                fingerprint,
                device,
                team,
                leave_days,
                normal_rules,
                work_mode,
                birthday,
            ):
                updated += 1
        except ValueError as exc:
            errors.append(str(exc))
    return updated, errors


@app.route("/employees", methods=["GET", "POST"])
@hr_required
def employees_admin():
    maps = employee_department_maps()
    if request.method == "POST":
        if not csrf_is_valid():
            flash("The form expired. Please refresh and try again.", "error")
            return redirect(url_for("employees_admin"))
        if request.form.get("bulk_save") == "1":
            updated, errors = save_employees_bulk_from_form()
            if updated:
                invalidate_form_meta()
                flash(f"Saved {updated} employee{'s' if updated != 1 else ''}.", "success")
            elif not errors:
                flash("No employee changes to save.", "error")
            for error in errors[:12]:
                flash(error, "error")
            if len(errors) > 12:
                flash(f"{len(errors) - 12} more row(s) failed.", "error")
            return redirect(url_for("employees_admin"))
        name = request.form.get("name", "")
        department_value = request.form.get("department", "").strip()
        fingerprint = request.form.get("fingerprint", "")
        device = request.form.get("device", "")
        team = request.form.get("team", "")
        leave_days = request.form.get("leave_days", str(user_store.DEFAULT_LEAVE_DAYS))
        normal_rules = request.form.get("normal_rules") == "1"
        work_mode = user_store.normalize_work_mode(request.form.get("work_mode"))
        birthday = request.form.get("birthday", "")
        if work_mode == user_store.WORK_MODE_REMOTE:
            device = user_store.REMOTE_DEVICE
        department_label = maps["labels"].get(department_value, "")
        if not attendance.is_sales_department(department_label):
            normal_rules = False
        errors = user_store.validate_employee(
            name,
            department_label,
            fingerprint,
            device,
            maps["label_set"],
            team=team,
        )
        birthday_issue = user_store.birthday_error(birthday)
        if birthday_issue:
            errors = list(errors) + [birthday_issue]
        if errors:
            for error in errors:
                flash(error, "error")
        else:
            try:
                user_store.create_employee(
                    name,
                    department_label,
                    fingerprint,
                    device,
                    team,
                    leave_days,
                    normal_rules,
                    work_mode,
                    birthday,
                )
                invalidate_form_meta()
                flash("Employee added.", "success")
            except ValueError as exc:
                flash(str(exc), "error")
        return redirect(url_for("employees_admin"))
    return render_template("employees.html", **employees_admin_context())


@app.route("/employees/leave-settings", methods=["POST"])
@hr_required
def employees_leave_settings():
    if not csrf_is_valid():
        flash("The form expired. Please refresh and try again.", "error")
        return redirect(url_for("employees_admin"))
    visible = request.form.get("leave_balance_visible") == "1"
    user_store.set_leave_balance_visible(visible)
    flash(
        "Leave balance is now visible on the Track page."
        if visible
        else "Leave balance is now hidden on the Track page.",
        "success",
    )
    return redirect(url_for("employees_admin"))


@app.route("/employees/pins/settings", methods=["POST"])
@hr_required
def employees_pin_settings():
    if not csrf_is_valid():
        flash("The form expired. Please refresh and try again.", "error")
        return redirect(url_for("employees_admin"))
    required = request.form.get("employee_pin_required") == "1"
    user_store.set_employee_pin_required(required)
    if required:
        flash(
            "Employees must now sign in to submit requests and open Track. "
            f"Anyone without their own PIN signs in with {user_store.DEFAULT_EMPLOYEE_PIN} and must choose a new PIN first.",
            "success",
        )
    else:
        flash("PIN sign-in is now optional. Employees can use the form and Track without signing in.", "success")
    return redirect(url_for("employees_admin"))


@app.route("/employees/pins/reset", methods=["POST"])
@hr_required
def employees_pin_reset():
    if not csrf_is_valid():
        flash("The form expired. Please refresh and try again.", "error")
        return redirect(url_for("employees_admin"))
    employee = user_store.find_employee_by_id(request.form.get("employee_id"))
    if not employee or not employee.get("active"):
        flash("Choose an active employee.", "error")
        return redirect(url_for("employees_admin"))
    user_store.reset_employee_pin(employee["id"])
    user_store.clear_employee_pin_failures(employee["fingerprint"])
    flash(
        f"PIN reset for {employee['name']} ({employee['department']}, fingerprint {employee['fingerprint']}). "
        f"They sign in with {user_store.DEFAULT_EMPLOYEE_PIN} and choose a new PIN. Their old sign-ins are ended.",
        "success",
    )
    return redirect(url_for("employees_admin"))


@app.route("/employees/branch-manager", methods=["POST"])
@hr_required
def employees_branch_manager():
    if not csrf_is_valid():
        flash("The form expired. Please refresh and try again.", "error")
        return redirect(url_for("employees_admin"))
    employee = user_store.find_employee_by_id(request.form.get("employee_id"))
    if not employee or not employee.get("active"):
        flash("Choose an active employee.", "error")
        return redirect(url_for("employees_admin"))
    if not attendance.is_sales_department(employee.get("department") or "") or not employee.get("team"):
        flash("Branch managers must be Sales employees linked to a branch team.", "error")
        return redirect(url_for("employees_admin"))
    make = request.form.get("branch_manager") == "1"
    user_store.set_employee_branch_manager(employee["id"], make)
    if make:
        flash(
            f"{employee['name']} is now the branch manager of {employee['team']}. "
            "The Sales manager sees their requests; the branch account no longer does.",
            "success",
        )
    else:
        flash(f"{employee['name']} is no longer a branch manager.", "success")
    return redirect(url_for("employees_admin"))


@app.route("/employees/job-role", methods=["POST"])
@hr_required
def employees_job_role():
    if not csrf_is_valid():
        flash("The form expired. Please refresh and try again.", "error")
        return redirect(url_for("employees_admin"))
    employee = user_store.find_employee_by_id(request.form.get("employee_id"))
    if not employee or not employee.get("active"):
        flash("Choose an active employee.", "error")
        return redirect(url_for("employees_admin"))
    allowed = user_store.job_roles_for(employee.get("department") or "")
    job_role = request.form.get("job_role", "").strip()
    if not allowed or (job_role and job_role not in allowed):
        flash("Choose a valid job role for this department.", "error")
        return redirect(url_for("employees_admin"))
    user_store.set_employee_job_role(employee["id"], job_role)
    flash(f"{employee['name']}: job role set to {job_role or 'none'}.", "success")
    return redirect(url_for("employees_admin"))


def team_employees_context(manager: dict) -> dict:
    department = (manager.get("department") or "").strip()
    team = (manager.get("team") or "").strip()
    employees = user_store.list_employees_for_team(department, team)
    team_requests = user_store.list_employee_change_requests_for_team(department, team)
    pending_by_employee = {}
    for item in team_requests:
        if (
            item["status"] == user_store.EMPLOYEE_CHANGE_PENDING
            and item["change_type"] == user_store.EMPLOYEE_CHANGE_JOB_ROLE
            and item.get("employee_id")
        ):
            pending_by_employee[int(item["employee_id"])] = item
    return {
        "manager": manager,
        "department": department,
        "team": team,
        "employees": employees,
        "devices": user_store.list_devices(),
        "job_roles": user_store.job_roles_for(department),
        "pending_job_role_ids": set(pending_by_employee.keys()),
        "pending_by_employee": pending_by_employee,
        "my_change_requests": team_requests,
    }


@app.route("/team-employees", methods=["GET"])
@login_required
def team_employees():
    manager = session["manager"]
    if not can_propose_employee_changes(manager):
        flash("Only team leaders can propose title changes.", "error")
        return redirect(url_for("dashboard"))
    return render_template("team_employees.html", **team_employees_context(manager))


@app.route("/team-employees/propose-job-role", methods=["POST"])
@login_required
def team_employees_propose_job_role():
    manager = session["manager"]
    if not can_propose_employee_changes(manager):
        flash("Only team leaders can propose title changes.", "error")
        return redirect(url_for("dashboard"))
    if not csrf_is_valid():
        flash("The form expired. Please refresh and try again.", "error")
        return redirect(url_for("team_employees"))

    department = (manager.get("department") or "").strip()
    team = (manager.get("team") or "").strip()
    employee = user_store.find_employee_by_id(request.form.get("employee_id"))
    if (
        not employee
        or not employee.get("active")
        or (employee.get("department") or "").strip().lower() != department.lower()
        or (employee.get("team") or "").strip().lower() != team.lower()
    ):
        flash("Choose an employee from your team.", "error")
        return redirect(url_for("team_employees"))

    allowed = user_store.job_roles_for(department)
    job_role = request.form.get("job_role", "").strip()
    if not allowed:
        flash("This department has no job roles.", "error")
        return redirect(url_for("team_employees"))
    if job_role and job_role not in allowed:
        flash("Choose a valid job role for this department.", "error")
        return redirect(url_for("team_employees"))
    if (employee.get("job_role") or "").strip() == job_role:
        flash("No job role change to submit.", "error")
        return redirect(url_for("team_employees"))
    if user_store.has_pending_employee_job_role(employee["id"]):
        flash("A pending title change already exists for this employee.", "error")
        return redirect(url_for("team_employees"))

    user_store.create_employee_change_request(
        change_type=user_store.EMPLOYEE_CHANGE_JOB_ROLE,
        requested_by=manager.get("username") or manager.get("name") or "",
        name=employee["name"],
        department=department,
        fingerprint=employee.get("fingerprint") or "",
        device=employee.get("device") or "",
        team=team,
        employee_id=employee["id"],
        current_job_role=employee.get("job_role") or "",
        proposed_job_role=job_role,
    )
    flash(f"Title change for {employee['name']} sent to HR for approval.", "success")
    return redirect(url_for("team_employees"))


@app.route("/team-employees/cancel-job-role", methods=["POST"])
@login_required
def team_employees_cancel_job_role():
    manager = session["manager"]
    if not can_propose_employee_changes(manager):
        flash("Only team leaders can cancel title requests.", "error")
        return redirect(url_for("dashboard"))
    if not csrf_is_valid():
        flash("The form expired. Please refresh and try again.", "error")
        return redirect(url_for("team_employees"))

    department = (manager.get("department") or "").strip()
    team = (manager.get("team") or "").strip()
    item = user_store.find_employee_change_request(request.form.get("request_id"))
    if (
        not item
        or item["status"] != user_store.EMPLOYEE_CHANGE_PENDING
        or item["change_type"] != user_store.EMPLOYEE_CHANGE_JOB_ROLE
        or (item.get("department") or "").strip().lower() != department.lower()
        or (item.get("team") or "").strip().lower() != team.lower()
    ):
        flash("Pending title request not found.", "error")
        return redirect(url_for("team_employees"))

    cancelled = user_store.cancel_employee_change_request(
        item["id"],
        manager.get("username") or manager.get("name") or "",
    )
    if cancelled:
        flash(f"Cancelled title request for {item['name']}. You can choose again.", "success")
    else:
        flash("Could not cancel this request.", "error")
    return redirect(url_for("team_employees"))


@app.route("/employees/changes/approve", methods=["POST"])
@hr_required
def employees_change_approve():
    if not csrf_is_valid():
        flash("The form expired. Please refresh and try again.", "error")
        return redirect(url_for("employees_admin"))
    manager = session["manager"]
    request_id = request.form.get("request_id")
    item, error = user_store.approve_employee_change_request(
        request_id,
        manager.get("username") or manager.get("name") or "hr",
        employee_department_maps()["label_set"],
    )
    if error:
        flash(error, "error")
    elif item:
        invalidate_form_meta()
        if item["change_type"] == user_store.EMPLOYEE_CHANGE_CREATE:
            flash(f"Approved: added {item['name']}.", "success")
        else:
            flash(
                f"Approved: {item['name']} title → {item['proposed_job_role'] or 'none'}.",
                "success",
            )
    else:
        flash("Request not found.", "error")
    return redirect(url_for("employees_admin"))


@app.route("/employees/changes/reject", methods=["POST"])
@hr_required
def employees_change_reject():
    if not csrf_is_valid():
        flash("The form expired. Please refresh and try again.", "error")
        return redirect(url_for("employees_admin"))
    manager = session["manager"]
    reason = request.form.get("rejection_reason", "").strip()
    if not reason:
        flash("Rejection reason is required.", "error")
        return redirect(url_for("employees_admin"))
    item = user_store.reject_employee_change_request(
        request.form.get("request_id"),
        manager.get("username") or manager.get("name") or "hr",
        reason,
    )
    if item:
        flash(f"Rejected change for {item['name']}.", "success")
    else:
        flash("Request not found or already reviewed.", "error")
    return redirect(url_for("employees_admin"))


@app.route("/employees/template.xlsx")
@hr_required
def employees_template():
    payload = build_xlsx_bytes(EMPLOYEE_HEADERS, EMPLOYEE_SAMPLE_ROWS)
    return Response(
        payload,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=be-employees-template.xlsx"},
    )


@app.route("/employees/import", methods=["POST"])
@hr_required
def employees_import():
    if not csrf_is_valid():
        flash("The form expired. Please refresh and try again.", "error")
        return redirect(url_for("employees_admin"))
    upload = request.files.get("sheet")
    if not upload or not upload.filename:
        flash("Choose an Excel or CSV file first.", "error")
        return redirect(url_for("employees_admin"))
    try:
        rows = parse_people_file(upload, max_rows=user_store.MAX_EMPLOYEE_IMPORT_ROWS)
        created, errors = user_store.import_employees(rows, employee_department_maps()["label_set"])
    except ValueError as exc:
        flash(str(exc), "error")
        return redirect(url_for("employees_admin"))
    if created["added"] or created["updated"]:
        invalidate_form_meta()
        flash(
            f"Imported {created['added']} new employee(s) and updated {created['updated']}.",
            "success",
        )
    elif not errors:
        flash("No employee rows found in the file.", "error")
    for error in errors[:12]:
        flash(error, "error")
    if len(errors) > 12:
        flash(f"{len(errors) - 12} more row(s) failed.", "error")
    return redirect(url_for("employees_admin"))


@app.route("/employees/edit", methods=["POST"])
@hr_required
def employees_edit():
    if not csrf_is_valid():
        flash("The form expired. Please refresh and try again.", "error")
        return redirect(url_for("employees_admin"))
    maps = employee_department_maps()
    try:
        employee_id = int(request.form.get("employee_id", "0"))
    except ValueError:
        employee_id = 0
    name = request.form.get("name", "")
    department_value = request.form.get("department", "").strip()
    fingerprint = request.form.get("fingerprint", "")
    device = request.form.get("device", "")
    team = request.form.get("team", "")
    leave_days = request.form.get("leave_days", str(user_store.DEFAULT_LEAVE_DAYS))
    department_label = maps["labels"].get(department_value, department_value)
    errors = user_store.validate_employee(
        name,
        department_label,
        fingerprint,
        device,
        maps["label_set"],
        employee_id,
        team,
    )
    if errors:
        for error in errors:
            flash(error, "error")
        return redirect(url_for("employees_admin"))
    try:
        if user_store.update_employee(
            employee_id,
            name,
            department_label,
            fingerprint,
            device,
            team,
            leave_days,
        ):
            invalidate_form_meta()
            flash("Employee updated.", "success")
        else:
            flash("Could not update that employee.", "error")
    except ValueError as exc:
        flash(str(exc), "error")
    return redirect(url_for("employees_admin"))


@app.route("/employees/bulk-edit", methods=["POST"])
@hr_required
def employees_bulk_edit():
    if not csrf_is_valid():
        flash("The form expired. Please refresh and try again.", "error")
        return redirect(url_for("employees_admin"))
    updated, errors = save_employees_bulk_from_form()
    if updated:
        invalidate_form_meta()
        flash(f"Saved {updated} employee{'s' if updated != 1 else ''}.", "success")
    elif not errors:
        flash("No employee changes to save.", "error")
    for error in errors[:12]:
        flash(error, "error")
    if len(errors) > 12:
        flash(f"{len(errors) - 12} more row(s) failed.", "error")
    return redirect(url_for("employees_admin"))


@app.route("/employees/delete", methods=["POST"])
@hr_required
def employees_delete():
    if not csrf_is_valid():
        flash("The form expired. Please refresh and try again.", "error")
        return redirect(url_for("employees_admin"))
    try:
        employee_id = int(request.form.get("employee_id", "0"))
    except ValueError:
        employee_id = 0
    if user_store.delete_employee(employee_id):
        invalidate_form_meta()
        flash("Employee deleted.", "success")
    else:
        flash("Could not delete that employee.", "error")
    return redirect(url_for("employees_admin"))


@app.route("/employees/bulk-delete", methods=["POST"])
@hr_required
def employees_bulk_delete():
    if not csrf_is_valid():
        flash("The form expired. Please refresh and try again.", "error")
        return redirect(url_for("employees_admin"))
    scope = (request.form.get("scope") or "selected").strip().lower()
    if scope == "all":
        deleted = user_store.delete_all_employees()
        if deleted:
            invalidate_form_meta()
            flash(f"Deleted all {deleted} employees.", "success")
        else:
            flash("No employees to delete.", "error")
        return redirect(url_for("employees_admin"))
    selected = request.form.getlist("selected")
    deleted = user_store.delete_employees(selected)
    if deleted:
        invalidate_form_meta()
        flash(f"Deleted {deleted} employee{'s' if deleted != 1 else ''}.", "success")
    else:
        flash("Select at least one employee to delete.", "error")
    return redirect(url_for("employees_admin"))


@app.route("/holidays", methods=["GET", "POST"])
@hr_required
def holidays_admin():
    if request.method == "POST":
        if not csrf_is_valid():
            flash("The form expired. Please refresh and try again.", "error")
            return redirect(url_for("holidays_admin"))
        added, errors = user_store.add_holidays(
            request.form.get("start_date", ""),
            request.form.get("end_date", ""),
            request.form.get("name", ""),
        )
        for error in errors:
            flash(error, "error")
        if added:
            invalidate_form_meta()
            flash(f"Added {added} official holiday{'s' if added != 1 else ''}. These days will not be deducted.", "success")
        return redirect(url_for("holidays_admin"))
    return render_template(
        "holidays.html",
        manager=session["manager"],
        holidays=user_store.list_holidays(),
    )


@app.route("/holidays/delete", methods=["POST"])
@hr_required
def holidays_delete():
    if not csrf_is_valid():
        flash("The form expired. Please refresh and try again.", "error")
        return redirect(url_for("holidays_admin"))
    try:
        holiday_id = int(request.form.get("holiday_id", "0"))
    except ValueError:
        holiday_id = 0
    if user_store.delete_holiday(holiday_id):
        invalidate_form_meta()
        flash("Holiday removed.", "success")
    else:
        flash("Could not delete that holiday.", "error")
    return redirect(url_for("holidays_admin"))


def read_attendance_file(upload) -> list:
    filename = (upload.filename or "").lower()
    raw = upload.read(attendance.MAX_ATTENDANCE_BYTES + 1)
    if len(raw) > attendance.MAX_ATTENDANCE_BYTES:
        raise ValueError("Attendance file is too large. Keep it under 8 MB.")
    fallback = attendance.detect_device_from_name(upload.filename or "")
    if filename.endswith(".xlsx"):
        return attendance.rows_from_mapped(
            parse_xlsx_bytes(raw, max_rows=attendance.MAX_ATTENDANCE_ROWS),
            fallback,
        )
    if filename.endswith(".csv"):
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise ValueError("Save the attendance file as CSV UTF-8 or use the machine .xls file.") from exc
        return attendance.rows_from_mapped(list(csv.DictReader(io.StringIO(text))), fallback)
    if filename.endswith(".xls"):
        return attendance.rows_from_xls(raw, fallback)
    raise ValueError("Upload the F8/F9/Maadi .xls file from the fingerprint machine.")


@app.route("/attendance", methods=["GET", "POST"])
@hr_required
def attendance_report():
    report = None
    if request.method == "POST":
        if not csrf_is_valid():
            flash("The form expired. Please refresh and try again.", "error")
            return redirect(url_for("attendance_report"))
        uploads = [item for item in request.files.getlist("sheets") if item and item.filename]
        if not uploads:
            flash("Upload the F8, F9, and/or Maadi sheet from the fingerprint machines.", "error")
            return redirect(url_for("attendance_report"))
        punches = []
        try:
            for upload in uploads:
                punches.extend(read_attendance_file(upload))
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(url_for("attendance_report"))
        if not punches:
            flash("No attendance rows were found in the file.", "error")
            return redirect(url_for("attendance_report"))
        unknown_device = sum(1 for item in punches if not item.get("device"))
        if unknown_device:
            flash("Some rows have no device. Name the files with F8, F9, or Maadi, or use the machine export.", "error")
        try:
            # Closing uses database requests only — Google Sheet is a display mirror.
            requests_rows = merge_local_requests([], "ALL")
        except Exception as exc:
            (BASE_DIR / "sheet_error.log").write_text(str(exc), encoding="utf-8")
            flash("Could not load form requests from the database.", "error")
            return redirect(url_for("attendance_report"))
        report = attendance.build_report(
            punches,
            requests_rows,
            user_store.list_employees(),
            user_store.holiday_map(),
        )
        export_rows = report.get("export_rows") or []
        registered_only = request.form.get("registered_only") == "1"
        if registered_only:
            skipped_keys = {
                (row.get("device") or "", row.get("fingerprint") or "")
                for row in export_rows
                if not row.get("registered")
            }
            skipped = len(skipped_keys)
            report["people"] = [
                person for person in report["people"]
                if person.get("registered")
            ]
            export_rows = [
                row for row in export_rows
                if row.get("registered")
            ]
            if skipped:
                flash(
                    f"Skipped {skipped} fingerprint(s) not in the employee list. Uncheck “Registered only” to include them.",
                    "success",
                )
        if request.form.get("department"):
            department = request.form.get("department", "").strip().lower()
            report["people"] = [
                person for person in report["people"]
                if person["department"].strip().lower() == department
            ]
            export_rows = [
                row for row in export_rows
                if (row.get("department") or "").strip().lower() == department
            ]
        if request.form.get("q", "").strip():
            needle = request.form.get("q", "").strip().lower()
            report["people"] = [
                person for person in report["people"]
                if needle in person["name"].lower() or needle in person["fingerprint"]
            ]
            export_rows = [
                row for row in export_rows
                if needle in (row.get("name") or "").lower() or needle in (row.get("fingerprint") or "")
            ]
        report["export_rows"] = export_rows
        report["registered_only"] = registered_only
        report["missing_total"] = sum(len(person["missing"]) for person in report["people"])
        report["late_total"] = sum(len(person.get("late") or []) for person in report["people"])
        report["short_total"] = sum(len(person.get("short") or []) for person in report["people"])
        report["covered_total"] = sum(len(person["covered"]) for person in report["people"])
        report["full_days_total"] = sum(1 for row in export_rows if row.get("deduction") == attendance.DEDUCTION_FULL)
        report["half_days_total"] = sum(1 for row in export_rows if row.get("deduction") == attendance.DEDUCTION_HALF)
        report["quarter_days_total"] = sum(1 for row in export_rows if row.get("deduction") == attendance.DEDUCTION_QUARTER)
        late_minutes = sum(person.get("late_minutes") or 0 for person in report["people"])
        short_minutes = sum(person.get("short_minutes") or 0 for person in report["people"])
        report["late_minutes_total"] = late_minutes
        report["short_minutes_total"] = short_minutes
        report["late_hours_total"] = attendance.decimal_hours(late_minutes)
        report["short_hours_total"] = attendance.decimal_hours(short_minutes)
        report["late_text_total"] = attendance.format_hours(late_minutes)
        report["short_text_total"] = attendance.format_hours(short_minutes)
        attach_payroll_adjustments(report)
        prune_attendance_exports()
        token = secrets.token_hex(12)
        store_attendance_report(token, report)
        session["attendance_export"] = token
        flash("Report built. Saved penalties and bonuses for this payroll cycle are included in the Excel file.", "success")
        return redirect(url_for("attendance_report"))
    else:
        token = session.get("attendance_export")
        payload = load_attendance_report(token or "")
        if payload and payload.get("report"):
            report = payload["report"]
            attach_payroll_adjustments(report)

    return render_template(
        "attendance.html",
        report=report,
        can_download=bool(load_attendance_report(session.get("attendance_export") or "")),
        departments=all_departments(active_only=False),
        devices=user_store.list_devices(),
    )


@app.route("/payroll-adjustments", methods=["GET", "POST"])
@hr_required
def payroll_adjustments_admin():
    cycle_start = (
        request.form.get("cycle_start")
        or request.args.get("cycle")
        or current_cycle_value()
    )[:10]
    department_filter = (request.form.get("department") or request.args.get("department") or "").strip()
    search_query = (request.form.get("q") or request.args.get("q") or "").strip()
    employees = user_store.employees_for_payroll_adjustments(cycle_start)

    if request.method == "POST":
        if not csrf_is_valid():
            flash("The form expired. Please refresh and try again.", "error")
            return redirect(url_for("payroll_adjustments_admin", cycle=cycle_start))
        if request.form.get("action") == "save":
            lookup = {
                f"{item.get('device') or ''}|{item.get('fingerprint') or ''}": item
                for item in employees
            }
            items = []
            errors = []
            count = max(0, int(request.form.get("employee_count") or 0))
            for index in range(count):
                device = request.form.get(f"device__{index}", "").strip()
                fingerprint = request.form.get(f"fingerprint__{index}", "").strip()
                name = request.form.get(f"name__{index}", "").strip()
                department = request.form.get(f"department__{index}", "").strip()
                person = lookup.get(f"{device}|{fingerprint}")
                label = name or (person or {}).get("name") or fingerprint or f"Row {index + 1}"
                try:
                    penalty_days = parse_day_amount(request.form.get(f"penalty__{index}", ""))
                    bonus_days = parse_day_amount(request.form.get(f"bonus__{index}", ""))
                    penalty_amount = parse_money_amount(request.form.get(f"penalty_money__{index}", ""))
                    bonus_amount = parse_money_amount(request.form.get(f"bonus_money__{index}", ""))
                except ValueError as exc:
                    errors.append(f"{label}: {exc}")
                    continue
                if not fingerprint:
                    continue
                items.append({
                    "device": device,
                    "fingerprint": fingerprint,
                    "name": name or (person or {}).get("name") or "",
                    "department": department or (person or {}).get("department") or "",
                    "penalty_days": penalty_days,
                    "bonus_days": bonus_days,
                    "penalty_amount": penalty_amount,
                    "bonus_amount": bonus_amount,
                })
            if errors:
                for error in errors[:8]:
                    flash(error, "error")
            else:
                manager = session.get("manager") or {}
                saved = user_store.save_payroll_adjustments(
                    cycle_start,
                    items,
                    manager.get("name") or manager.get("username") or "HR",
                )
                flash(
                    f"Saved penalties and bonuses for {saved} employee{'s' if saved != 1 else ''}. "
                    "They will appear automatically when you build the attendance report.",
                    "success",
                )
            redirect_args = {"cycle": cycle_start}
            if department_filter:
                redirect_args["department"] = department_filter
            if search_query:
                redirect_args["q"] = search_query
            return redirect(url_for("payroll_adjustments_admin", **redirect_args))

    if department_filter:
        employees = [
            item for item in employees
            if str(item.get("department") or "").strip().lower() == department_filter.lower()
        ]
    if search_query:
        needle = search_query.lower()
        employees = [
            item for item in employees
            if needle in str(item.get("name") or "").lower()
            or needle in str(item.get("fingerprint") or "")
        ]
    cycle_label = next(
        (item["label"] for item in payroll_cycles() if item["start"] == cycle_start),
        cycle_start,
    )
    return render_template(
        "payroll_adjustments.html",
        employees=employees,
        cycle_start=cycle_start,
        cycle_label=cycle_label,
        cycles=payroll_cycles(),
        departments=all_departments(active_only=False),
        department_filter=department_filter,
        search_query=search_query,
    )


def kpi_employees_for(manager: dict, cycle_start: str) -> list:
    evaluations = user_store.kpi_evaluations_map(cycle_start)
    rows = []
    for employee in user_store.list_employees():
        if not employee.get("active", True):
            continue
        department = employee.get("department") or ""
        team = employee.get("team") or ""
        if not kpi_enabled_for(department):
            continue
        if not can_review_row(manager, {"Department": department, "Team": team}):
            continue
        device = user_store.normalize_device(employee.get("device") or "")
        fingerprint = user_store.normalize_fingerprint_id(employee.get("fingerprint"))
        if not fingerprint:
            continue
        evaluation = evaluations.get((device, fingerprint))
        kpi_amount = evaluation["kpi_amount"] if evaluation else float(employee.get("kpi_amount") or 0)
        job_role = employee.get("job_role") or ""
        role_set = job_role if job_role in KPI_CRITERIA_SETS else ""
        if job_role and not role_set and not evaluation:
            continue
        needs_role = bool(user_store.job_roles_for(department)) and not job_role
        # A saved evaluation keeps the criteria it was scored with, even if the role changed since.
        criteria_set = evaluation["criteria_set"] if evaluation else role_set
        criteria = kpi_criteria_for(criteria_set)
        status = evaluation["status"] if evaluation else ""
        approved = status == user_store.KPI_STATUS_APPROVED
        result = kpi_result(evaluation["scores"], kpi_amount, criteria) if evaluation else None
        row = {
            "name": employee.get("name") or "",
            "department": department,
            "team": team,
            "job_role": job_role,
            "criteria_set": criteria_set,
            "needs_role": needs_role and not evaluation,
            "role_changed": bool(evaluation) and bool(role_set) and criteria_set != role_set,
            "device": device,
            "fingerprint": fingerprint,
            "kpi_amount": kpi_amount,
            "scores": evaluation["scores"] if evaluation else {},
            "evaluated": bool(evaluation),
            "status": status,
            "approved": approved,
            "pending": status == user_store.KPI_STATUS_PENDING,
            "result": result,
            "payout_result": result if approved else None,
            "updated_by": evaluation["updated_by"] if evaluation else "",
            "approved_by": evaluation["approved_by"] if evaluation else "",
        }
        row["can_score"] = can_score_kpi_person(manager, row)
        rows.append(row)
    rows.sort(key=lambda item: (item["department"].lower(), item["team"].lower(), item["name"].lower()))
    return rows


def kpi_filter_options(employees: list) -> dict:
    teams = {}
    for person in employees:
        department = person["department"]
        teams.setdefault(department, set())
        if person["team"]:
            teams[department].add(person["team"])
    return {department: sorted(values, key=str.lower) for department, values in sorted(teams.items())}


def kpi_filtered(employees: list, department: str, team: str) -> list:
    department = department.strip().lower()
    team = team.strip().lower()
    return [
        person for person in employees
        if (not department or person["department"].strip().lower() == department)
        and (not team or person["team"].strip().lower() == team)
    ]


def kpi_groups(employees: list) -> list:
    """One group per criteria set, in KPI_CRITERIA_SETS order; employees still missing a role are left out."""
    groups = []
    for criteria_set in KPI_CRITERIA_SETS:
        members = [
            person for person in employees
            if not person["needs_role"] and person["criteria_set"] == criteria_set
        ]
        if members:
            groups.append({
                "criteria_set": criteria_set,
                "label": kpi_criteria_set_label(criteria_set),
                "criteria": kpi_criteria_for(criteria_set),
                "employees": members,
            })
    return groups


def kpi_request_filters(manager: dict) -> tuple[str, str]:
    if not is_hr(manager):
        return "", ""
    return (request.values.get("dept") or "").strip(), (request.values.get("team") or "").strip()


def _kpi_save_to_cycles(cycle_keys: list, items: list, actor: str) -> int:
    saved = 0
    for cycle_key in cycle_keys:
        saved += user_store.save_kpi_evaluations(cycle_key, items, actor)
    return saved


@app.route("/kpi", methods=["GET", "POST"])
@login_required
def kpi_admin():
    manager = session.get("manager") or {}
    if not can_manage_kpi(manager):
        flash("KPI evaluation is not enabled for your department yet.", "error")
        return redirect(url_for("dashboard"))
    cycles = kpi_cycles()
    cycle_starts = {item["start"] for item in cycles}
    default_cycle = cycles[0]["start"] if cycles else current_cycle_value()
    cycle_param = (request.form.get("cycle_start") or request.args.get("cycle") or default_cycle).strip()
    history_bulk = cycle_param == KPI_HISTORY_BULK_VALUE
    if history_bulk:
        cycle_start = KPI_HISTORY_BULK_VALUE
        eval_cycle = KPI_HISTORY_BULK_CYCLES[-1]
        target_cycles = list(KPI_HISTORY_BULK_CYCLES)
        cycle_label = KPI_HISTORY_BULK_LABEL
    else:
        cycle_start = cycle_param[:10]
        if cycle_start not in cycle_starts:
            cycle_start = default_cycle
        eval_cycle = cycle_start
        target_cycles = [cycle_start]
        cycle_label = kpi_month_label_for(cycle_start)
    all_employees = kpi_employees_for(manager, eval_cycle)
    if history_bulk:
        all_employees = [
            person for person in all_employees
            if " ".join(person["department"].strip().lower().split()) in KPI_HISTORY_BULK_DEPARTMENTS
        ]
    show_money = is_hr(manager)
    dept_filter, team_filter = kpi_request_filters(manager)
    filtered = kpi_filtered(all_employees, dept_filter, team_filter)
    groups = kpi_groups(filtered)
    employees = [person for group in groups for person in group["employees"]]
    missing_role = [person for person in filtered if person["needs_role"]]
    redirect_args = {"cycle": cycle_start}
    if dept_filter:
        redirect_args["dept"] = dept_filter
    if team_filter:
        redirect_args["team"] = team_filter

    can_approve = can_approve_kpi(manager)
    actor = manager.get("name") or manager.get("username") or ""

    if request.method == "POST":
        if not csrf_is_valid():
            flash("The form expired. Please refresh and try again.", "error")
            return redirect(url_for("kpi_admin", **redirect_args))
        action = (request.form.get("kpi_action") or "save").strip().lower()
        allowed = {
            f"{item['device']}|{item['fingerprint']}": item
            for item in all_employees
            if not item["needs_role"]
        }
        items = []
        errors = []
        count = max(0, int(request.form.get("employee_count") or 0))

        if action == "approve":
            if not can_approve:
                flash("Only the department manager or HR can approve KPI evaluations.", "error")
                return redirect(url_for("kpi_admin", **redirect_args))
            selected = set(request.form.getlist("approve_selected"))
            for person in all_employees:
                key = f"{person['device']}|{person['fingerprint']}"
                if key not in selected or not person["evaluated"] or person["needs_role"]:
                    continue
                if not person["scores"]:
                    continue
                items.append({
                    "device": person["device"],
                    "fingerprint": person["fingerprint"],
                    "name": person["name"],
                    "department": person["department"],
                    "team": person["team"],
                    "criteria_set": person["criteria_set"],
                    "kpi_amount": None,
                    "scores": {
                        key: person["scores"].get(key, 0)
                        for key in user_store.KPI_CRITERIA_KEYS
                    },
                    "status": user_store.KPI_STATUS_APPROVED,
                    "approved_by": actor,
                })
            if not items:
                flash("Select at least one submitted evaluation to approve.", "error")
            else:
                saved = _kpi_save_to_cycles(target_cycles, items, actor)
                if history_bulk:
                    flash(
                        f"Approved KPI for {len(items)} employee{'s' if len(items) != 1 else ''} "
                        f"across {len(target_cycles)} history cycles ({saved} rows).",
                        "success",
                    )
                else:
                    flash(f"Approved KPI for {saved} employee{'s' if saved != 1 else ''}.", "success")
            return redirect(url_for("kpi_admin", **redirect_args))

        for index in range(count):
            device = request.form.get(f"device__{index}", "").strip()
            fingerprint = request.form.get(f"fingerprint__{index}", "").strip()
            person = allowed.get(f"{device}|{fingerprint}")
            if not person or not person.get("can_score"):
                continue
            label = person["name"] or fingerprint
            criteria = kpi_criteria_for(person["criteria_set"])
            try:
                kpi_amount = (
                    parse_money_amount(request.form.get(f"kpi_amount__{index}", ""))
                    if show_money
                    else None
                )
                scores = {
                    item["key"]: parse_kpi_score(request.form.get(f"{item['key']}__{index}", ""))
                    for item in criteria
                }
            except ValueError as exc:
                errors.append(f"{label}: {exc}")
                continue
            filled = [value for value in scores.values() if value is not None]
            clear = request.form.get(f"clear__{index}") == "1"
            if filled and len(filled) != len(scores):
                errors.append(f"{label}: fill all {len(scores)} KPI scores or leave them all empty.")
                continue
            if not filled and not clear:
                # Empty row: leave evaluation untouched (other groups share this form).
                if show_money and kpi_amount is not None and person["evaluated"]:
                    items.append({
                        "device": person["device"],
                        "fingerprint": person["fingerprint"],
                        "name": person["name"],
                        "department": person["department"],
                        "team": person["team"],
                        "criteria_set": person["criteria_set"],
                        "kpi_amount": kpi_amount,
                        "scores": {
                            key: person["scores"].get(key, 0)
                            for key in user_store.KPI_CRITERIA_KEYS
                        },
                        "status": person["status"] or user_store.KPI_STATUS_PENDING,
                        "approved_by": person.get("approved_by") or "",
                        "approved_at": person.get("approved_at") or "",
                    })
                continue
            if clear and not filled:
                items.append({
                    "device": person["device"],
                    "fingerprint": person["fingerprint"],
                    "name": person["name"],
                    "department": person["department"],
                    "team": person["team"],
                    "criteria_set": person["criteria_set"],
                    "kpi_amount": kpi_amount,
                    "scores": None,
                })
                continue
            # Unused score columns stay 0.
            full_scores = {key: 0.0 for key in user_store.KPI_CRITERIA_KEYS}
            for key, value in scores.items():
                full_scores[key] = value
            # Team leaders always submit as pending; managers/HR can save as pending
            # (approve is a separate action) unless they use save_approve.
            if action == "save_approve" and can_approve:
                status = user_store.KPI_STATUS_APPROVED
            else:
                status = user_store.KPI_STATUS_PENDING
            items.append({
                "device": person["device"],
                "fingerprint": person["fingerprint"],
                "name": person["name"],
                "department": person["department"],
                "team": person["team"],
                "criteria_set": person["criteria_set"],
                "kpi_amount": kpi_amount,
                "scores": full_scores,
                "status": status,
                "approved_by": actor if status == user_store.KPI_STATUS_APPROVED else "",
            })
        if errors:
            for error in errors[:8]:
                flash(error, "error")
        else:
            saved = _kpi_save_to_cycles(target_cycles, items, actor)
            people = len(items)
            if history_bulk:
                flash(
                    f"Saved KPI for {people} employee{'s' if people != 1 else ''} "
                    f"across {len(target_cycles)} history cycles ({saved} rows)"
                    + (" — approved." if action == "save_approve" and can_approve else " — pending approval."),
                    "success",
                )
            elif action == "save_approve" and can_approve:
                flash(f"Saved and approved KPI for {saved} employee{'s' if saved != 1 else ''}.", "success")
            else:
                flash(
                    f"Submitted KPI for {saved} employee{'s' if saved != 1 else ''}. "
                    "Waiting for manager approval."
                    if not can_approve
                    else f"Saved KPI for {saved} employee{'s' if saved != 1 else ''} (pending approval).",
                    "success",
                )
        return redirect(url_for("kpi_admin", **redirect_args))

    totals = {
        "kpi_amount": round(sum(item["kpi_amount"] for item in employees), 2),
        "payout_amount": round(
            sum(item["payout_result"]["payout_amount"] for item in employees if item["payout_result"]),
            2,
        ),
        "evaluated": sum(1 for item in employees if item["evaluated"]),
        "approved": sum(1 for item in employees if item["approved"]),
        "pending": sum(1 for item in employees if item["pending"]),
    }
    return render_template(
        "kpi.html",
        manager=manager,
        employees=employees,
        groups=groups,
        missing_role=missing_role,
        score_max=KPI_SCORE_MAX,
        full_payout_at=KPI_FULL_PAYOUT_AT,
        cycle_start=cycle_start,
        cycle_label=cycle_label,
        cycles=cycles,
        history_bulk=history_bulk,
        history_bulk_value=KPI_HISTORY_BULK_VALUE,
        history_bulk_label=KPI_HISTORY_BULK_LABEL,
        show_history_bulk=(
            is_hr(manager)
            or " ".join(str(manager.get("department") or "").strip().lower().split())
            in KPI_HISTORY_BULK_DEPARTMENTS
        ),
        totals=totals,
        show_money=show_money,
        can_approve=can_approve,
        show_filters=is_hr(manager),
        filter_options=kpi_filter_options(all_employees),
        dept_filter=dept_filter,
        team_filter=team_filter,
        export_args=redirect_args,
    )


def kpi_export_people(employees: list) -> list:
    """People ready for Excel export (must have a role / criteria set)."""
    return [person for person in employees if not person.get("needs_role")]


def kpi_employees_by_department(employees: list) -> list:
    grouped = {}
    for person in employees:
        department = (person.get("department") or "").strip() or "Other"
        grouped.setdefault(department, []).append(person)
    return sorted(grouped.items(), key=lambda item: item[0].lower())


def kpi_shared_criteria_set(employees: list) -> str | None:
    sets = {(person.get("criteria_set") or "") for person in employees}
    if len(sets) != 1:
        return None
    return next(iter(sets))


def kpi_export_criteria(employees: list, criteria_set: str | None = None) -> list:
    """Named criteria when everyone shares one set; otherwise generic score columns."""
    shared = criteria_set if criteria_set is not None else kpi_shared_criteria_set(employees)
    if shared is not None:
        return kpi_criteria_for(shared)
    used_keys = set()
    for person in employees:
        for item in kpi_criteria_for(person.get("criteria_set") or ""):
            used_keys.add(item["key"])
    if not used_keys:
        used_keys = set(user_store.KPI_CRITERIA_KEYS)
    return [
        {
            "key": key,
            "ar": f"معيار {index}",
            "en": f"Criterion {index}",
            "weight": 0,
        }
        for index, key in enumerate(user_store.KPI_CRITERIA_KEYS, start=1)
        if key in used_keys
    ]


def kpi_export_sheet(
    employees: list,
    cycle_start: str,
    show_money: bool = True,
    criteria_set: str | None = None,
    sheet_name: str | None = None,
) -> dict:
    criteria = kpi_export_criteria(employees, criteria_set)
    headers = [
        "الاسم",
        "رقم البصمه",
        "الجهاز",
        "القسم",
        "التيم",
        "الوظيفة",
        "قيمة الـ KPI",
        *[
            (
                f"{item['ar']} / {item['en']}"
                if not item.get("weight")
                else f"{item['ar']} / {item['en']} (من {KPI_SCORE_MAX} · {int(round(item['weight'] * 100))}%)"
            )
            for item in criteria
        ],
        "إجمالي التقييم %",
        "نسبة الـ KPI المستحقة %",
        "المبلغ المستحق",
        "حالة الاعتماد",
        "قيّمه",
        "اعتمده",
    ]
    money_columns = {6, 6 + len(criteria) + 3}
    rows = []
    total_amount = 0.0
    total_payout = 0.0
    for person in employees:
        result = person["result"]
        payout = person.get("payout_result")
        total_amount += person["kpi_amount"]
        if payout:
            total_payout += payout["payout_amount"]
        if person.get("approved"):
            status_label = "معتمد"
        elif person.get("pending"):
            status_label = "بانتظار الاعتماد"
        else:
            status_label = "لم يتم التقييم"
        person_keys = {item["key"] for item in kpi_criteria_for(person.get("criteria_set") or "")}
        rows.append([
            person["name"],
            person["fingerprint"],
            person["device"],
            person["department"],
            person["team"],
            person["job_role"],
            person["kpi_amount"],
            *[
                person["scores"].get(item["key"], "") if result and item["key"] in person_keys else ""
                for item in criteria
            ],
            result["total"] if result else "",
            payout["payout_percent"] if payout else "",
            payout["payout_amount"] if payout else "",
            status_label,
            person["updated_by"],
            person.get("approved_by") or "",
        ])
    blank_scores = [""] * len(criteria)
    if show_money:
        rows.append([
            "الإجمالي", "", "", "", "", "", round(total_amount, 2), *blank_scores,
            "", "", round(total_payout, 2), "", "", "",
        ])
    numeric_columns = set(range(6, 6 + len(criteria) + 4))
    if not show_money:
        keep = [index for index in range(len(headers)) if index not in money_columns]
        numeric_columns = {keep.index(index) for index in numeric_columns if index in keep}
        headers = [headers[index] for index in keep]
        rows = [[row[index] for index in keep] for row in rows]
    if sheet_name:
        name = sheet_name
    elif criteria_set:
        name = kpi_criteria_set_label(criteria_set)
    else:
        name = f"KPI {kpi_month_label_for(cycle_start)}"
    return {
        "name": str(name)[:31],
        "headers": headers,
        "rows": rows,
        "numeric_columns": numeric_columns,
    }


@app.route("/kpi/export.xlsx")
@login_required
def kpi_export():
    manager = session.get("manager") or {}
    if not can_manage_kpi(manager):
        flash("KPI evaluation is not enabled for your department yet.", "error")
        return redirect(url_for("dashboard"))
    cycles = kpi_cycles()
    default_cycle = cycles[0]["start"] if cycles else current_cycle_value()
    cycle_param = (request.args.get("cycle") or default_cycle).strip()
    history_bulk = cycle_param == KPI_HISTORY_BULK_VALUE
    if history_bulk:
        cycle_start = KPI_HISTORY_BULK_CYCLES[-1]
        export_name = "history-bulk"
    else:
        cycle_start = cycle_param[:10]
        if cycle_start not in {item["start"] for item in cycles}:
            cycle_start = default_cycle
        export_name = cycle_start
    dept_filter, team_filter = kpi_request_filters(manager)
    employees = kpi_employees_for(manager, cycle_start)
    if history_bulk:
        employees = [
            person for person in employees
            if " ".join(person["department"].strip().lower().split()) in KPI_HISTORY_BULK_DEPARTMENTS
        ]
    people = kpi_export_people(kpi_filtered(employees, dept_filter, team_filter))
    show_money = is_hr(manager)
    used_sheet_names = set()

    def _unique_sheet_name(label: str) -> str:
        base = re.sub(r'[\\/*?:\[\]]', "-", str(label or "Sheet")).strip() or "Sheet"
        base = base[:31]
        name = base
        index = 2
        while name.lower() in used_sheet_names:
            suffix = f" ({index})"
            name = f"{base[: max(1, 31 - len(suffix))]}{suffix}"
            index += 1
        used_sheet_names.add(name.lower())
        return name

    sheets = [
        kpi_export_sheet(people, cycle_start, show_money=show_money, sheet_name=_unique_sheet_name("All")),
    ]
    for department, members in kpi_employees_by_department(people):
        sheets.append(
            kpi_export_sheet(
                members,
                cycle_start,
                show_money=show_money,
                sheet_name=_unique_sheet_name(department),
            )
        )
    if is_hr(manager):
        scope = "-".join(
            part for part in (
                user_store.slug_from_label(dept_filter),
                user_store.slug_from_label(team_filter),
            ) if part
        ) or "all"
    else:
        scope = user_store.slug_from_label(manager.get("department") or "") or "kpi"
    if manager_role(manager) == "team" and manager.get("team"):
        scope = f"{scope}-{user_store.slug_from_label(manager['team'])}"
    return Response(
        build_xlsx_workbook(sheets),
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename=kpi-{scope}-{export_name}.xlsx"},
    )


@app.route("/kpi/history-bulk")
@login_required
@hr_required
def kpi_history_bulk():
    """Compatibility redirect: history pack is a cycle option on the main KPI page."""
    return redirect(url_for("kpi_admin", cycle=KPI_HISTORY_BULK_VALUE))


def prune_attendance_exports() -> None:
    now = time.time()
    expired = [token for token, item in ATTENDANCE_EXPORTS.items() if now - item["at"] > ATTENDANCE_EXPORT_SECONDS]
    for token in expired:
        ATTENDANCE_EXPORTS.pop(token, None)
        path = ATTENDANCE_REPORT_DIR / f"{token}.json"
        if path.exists():
            try:
                path.unlink()
            except OSError:
                pass
    if ATTENDANCE_REPORT_DIR.exists():
        for path in ATTENDANCE_REPORT_DIR.glob("*.json"):
            token = path.stem
            if token in ATTENDANCE_EXPORTS:
                continue
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                try:
                    path.unlink()
                except OSError:
                    pass
                continue
            if now - float(payload.get("at") or 0) > ATTENDANCE_EXPORT_SECONDS:
                try:
                    path.unlink()
                except OSError:
                    pass


try:
    user_store.init_db()
    ATTENDANCE_REPORT_DIR.mkdir(parents=True, exist_ok=True)
except Exception as startup_exc:
    try:
        (BASE_DIR / "startup_error.log").write_text(str(startup_exc), encoding="utf-8")
    except OSError:
        pass


@app.route("/attendance/export.xlsx")
@hr_required
def attendance_export():
    prune_attendance_exports()
    token = session.get("attendance_export")
    payload = load_attendance_report(token or "")
    report = (payload or {}).get("report")
    if not report:
        flash("Build the report first, then download the Excel file.", "error")
        return redirect(url_for("attendance_report"))
    return Response(
        attendance_workbook_bytes(report),
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=attendance-calculated.xlsx"},
    )


if __name__ == "__main__":
    app.run(debug=False, host="127.0.0.1", port=5000)
