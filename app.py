from flask import Flask, render_template, request, redirect, session, url_for, flash, get_flashed_messages, jsonify, make_response
from datetime import datetime
from functools import wraps
import hmac
import json
import os
import random
import re
import time
import uuid
import psycopg2
from psycopg2.extras import RealDictCursor, Json
from psycopg2 import pool
from dotenv import load_dotenv
from flask_wtf.csrf import CSRFError, CSRFProtect
from itsdangerous import BadSignature, URLSafeSerializer
from werkzeug.security import generate_password_hash, check_password_hash

EMAIL_REGEX = r"^[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+$"
PHONE_REGEX = r"^[1-9][0-9]{9,14}$"

load_dotenv()


def require_env(name):
    value = os.environ.get(name)
    if not value:
        raise RuntimeError(f"{name} is not set. Copy .env.example to .env and fill it in.")
    return value


DEBUG = os.environ.get("FLASK_DEBUG") == "1"

app = Flask(__name__)
app.config.update(
    SECRET_KEY=require_env("SECRET_KEY"),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=not DEBUG,  # HTTPS only, except in local development
    WTF_CSRF_TIME_LIMIT=None,  # valid for the whole session, so long tests can still be submitted
)
CSRFProtect(app)

ADMIN_USERNAME = require_env("ADMIN_USERNAME")
ADMIN_PASSWORD = require_env("ADMIN_PASSWORD")

# NeonDB Connection
DATABASE_URL = require_env("DATABASE_URL")

# Connection pool for better performance
db_pool = pool.ThreadedConnectionPool(
    minconn=1,
    maxconn=10,
    dsn=DATABASE_URL
)

# Neon closes connections that sit idle, so those are checked before they are used again.
IDLE_CHECK_SECONDS = 30
last_released = {}


def get_conn():
    """Get a working connection from the pool."""
    while True:
        conn = db_pool.getconn()
        if time.monotonic() - last_released.pop(id(conn), float("-inf")) < IDLE_CHECK_SECONDS:
            return conn
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
            return conn
        except (psycopg2.OperationalError, psycopg2.InterfaceError):
            # Drop it and take another. If the database is down, getconn raises.
            db_pool.putconn(conn, close=True)


def release_conn(conn):
    """Return connection to the pool."""
    last_released[id(conn)] = time.monotonic()
    db_pool.putconn(conn)


def undo(conn):
    """Roll back after an error, which may be that the connection was lost."""
    try:
        conn.rollback()
    except psycopg2.Error:
        pass


# ---------------- Helper functions ----------------

def student_required(view):
    """Only lets signed-in students through."""
    @wraps(view)
    def wrapped(*args, **kwargs):
        if "student_id" not in session:
            flash("Please log in first", "error")
            return redirect(url_for("log_in"))
        return view(*args, **kwargs)
    return wrapped


def admin_required(view):
    """Only lets visitors through who have passed the administrator check."""
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("is_admin"):
            if request.method == "DELETE":
                return jsonify({"error": "Unauthorized"}), 401
            flash("Please verify that you are an administrator", "error")
            return redirect(url_for("admin_confirm"))
        return view(*args, **kwargs)
    return wrapped


def reset_session():
    """Sign out, but keep the latest error so the next page can show it."""
    errors = [message for message in session.get("_flashes", []) if message[0] == "error"]
    session.clear()
    if errors:
        session["_flashes"] = errors[-1:]


@app.errorhandler(CSRFError)
def handle_csrf_error(error):
    if request.method == "DELETE":
        return jsonify({"error": "Your session has expired. Reload the page and try again."}), 400
    flash("Your session has expired. Please try again.", "error")
    return redirect(request.path)


def password_matches(stored, given):
    # Passwords from before upgrade_passwords.py was run aren't hashes and never match.
    return bool(stored) and stored.startswith(("scrypt:", "pbkdf2:")) and check_password_hash(stored, given)


def get_student_by_roll_no(roll_no):
    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT * FROM students WHERE student_roll_no = %s LIMIT 1", (roll_no,))
            return cur.fetchone()
    finally:
        release_conn(conn)


def get_student_by_email(email):
    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT * FROM students WHERE student_email = %s LIMIT 1", (email,))
            return cur.fetchone()
    finally:
        release_conn(conn)


def get_student_by_id(student_id):
    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT * FROM students WHERE student_id = %s LIMIT 1", (student_id,))
            return cur.fetchone()
    finally:
        release_conn(conn)


# Courses and tests don't always spell these the same way: "IT" and "IV" in one place,
# "Information Technology" and "Semester IV" in another.
BRANCH_NAMES = {
    "CO": "Computer Engineering",
    "IT": "Information Technology",
    "CBS": "Cyber Security",
}


def full_branch(branch):
    return BRANCH_NAMES.get(branch, branch)


@app.template_filter("short_semester")
def short_semester(semester):
    return (semester or "").removeprefix("Semester ")


def full_semester(semester):
    return f"Semester {short_semester(semester)}" if semester else semester


def branch_spellings(branch):
    full = full_branch(branch)
    return [full] + [short for short, name in BRANCH_NAMES.items() if name == full]


def semester_spellings(semester):
    return [full_semester(semester), short_semester(semester)]


@app.template_filter("minutes")
def duration_minutes(duration):
    """Durations are stored as "20" or "30 minutes"."""
    number = re.search(r"\d+", str(duration or ""))
    return int(number[0]) if number and int(number[0]) else 20


def get_course_by_code_branch_semester(code, branch, semester):
    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """SELECT * FROM courses 
                   WHERE course_code = %s AND course_branch = ANY(%s) AND course_semester = ANY(%s) 
                   LIMIT 1""",
                (code, branch_spellings(branch), semester_spellings(semester))
            )
            return cur.fetchone()
    finally:
        release_conn(conn)
        
def get_course_by_name_branch_semester(name, branch, semester):
    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """SELECT * FROM courses 
                   WHERE course_name = %s AND course_branch = ANY(%s) AND course_semester = ANY(%s) 
                   LIMIT 1""",
                (name, branch_spellings(branch), semester_spellings(semester))
            )
            return cur.fetchone()
    finally:
        release_conn(conn)


def with_lettered_options(question):
    """Questions are stored with options_a to options_d, or with a list of options
    and the text of the correct one. Turns the second kind into the first."""
    options = question.get("options")
    if not isinstance(options, list):
        return question

    question = dict(question)
    answer = question.get("correct_answer")
    question["correct_answer"] = ""
    for letter, option in zip("abcd", options):
        question[f"options_{letter}"] = option
        if option == answer and not question["correct_answer"]:
            question["correct_answer"] = f"option_{letter}"
    return question


# Options that read best after the others.
CLOSING_OPTION = re.compile(r"(both|all|neither|none)( of (the above|these|them))?\.?", re.IGNORECASE)
# Options such as "A and B", which only make sense in the original order.
LETTER_OPTION = re.compile(r"(both |only )?[A-D](( and | or | & |, ?)[A-D])+( only)?\.?", re.IGNORECASE)


def shuffle_options(question, seed):
    """Mixes the options. The same seed always gives the same order, so a page
    and its submission agree without storing anything."""
    letters = [letter for letter in "abcd" if question.get(f"options_{letter}")]
    texts = {letter: str(question[f"options_{letter}"]).strip() for letter in letters}
    if any(LETTER_OPTION.fullmatch(text) for text in texts.values()):
        return question

    closing = [letter for letter in letters if CLOSING_OPTION.fullmatch(texts[letter])]
    order = [letter for letter in letters if letter not in closing]
    random.Random(seed).shuffle(order)

    shuffled = dict(question)
    for new, old in zip(letters, order + closing):
        shuffled[f"options_{new}"] = question[f"options_{old}"]
        if question.get("correct_answer", "").lower() == f"option_{old}":
            shuffled["correct_answer"] = f"option_{new}"
    return shuffled


def option_text(question, choice):
    """The text of a choice such as "option_a"."""
    return question.get(f"options_{choice[-1:]}") if choice else None


def questions_problem(questions):
    """What is wrong with an uploaded list of questions, or None if it can be used."""
    if not isinstance(questions, list) or not questions:
        return "'questions' must be a list with at least one question!"

    for i, question in enumerate(questions, start=1):
        if not isinstance(question, dict) or not str(question.get("question") or "").strip():
            return f"Question {i} has no question text!"

        options = question.get("options")
        if isinstance(options, list) and len(options) > 4:
            return f"Question {i} has more than four options!"

        question = with_lettered_options(question)
        options = {f"option_{letter}": question.get(f"options_{letter}") for letter in "abcd"}
        options = {key: str(text).strip() for key, text in options.items() if text not in (None, "")}
        if len(set(options.values())) < 2:
            return f"Question {i} needs at least two different options!"

        if str(question.get("correct_answer") or "").lower() not in options:
            return f"Question {i} has a correct answer that isn't one of its options!"
    return None


MODULE_NUMBERS = {"I": 1, "II": 2, "III": 3, "IV": 4, "V": 5, "VI": 6, "VII": 7, "VIII": 8}


def test_order(test):
    """Sorts tests by course, then module number, then the order they were added."""
    module = re.match(r"Module ([IV]+)\b", test.get("test_description") or "")
    return (
        test.get("course_name") or "",
        MODULE_NUMBERS.get(module[1], 99) if module else 99,
        test.get("created_timestamp") or datetime.min,
        test.get("test_name") or "",
    )


# Time allowed after the deadline for the page to submit itself.
SUBMIT_GRACE_SECONDS = 30
attempt_signer = URLSafeSerializer(app.secret_key, salt="test-attempt")


def attempt_deadline(test):
    """When the student's current attempt ends. Reloading the page keeps the same deadline."""
    now = int(time.time())
    running = {key: end for key, end in session.get("deadlines", {}).items() if end > now}
    deadline = running.pop(test["test_id"], None) or now + duration_minutes(test.get("test_duration")) * 60
    # The session is a cookie, so only the latest few are kept.
    latest = sorted(running.items(), key=lambda item: item[1])[-19:]
    session["deadlines"] = {**dict(latest), test["test_id"]: deadline}
    return deadline


def submitted_in_time(token, test_id):
    try:
        student_id, attempted_test, deadline = attempt_signer.loads(token or "")
    except (BadSignature, ValueError):
        return False
    return (student_id == session["student_id"] and attempted_test == test_id
            and time.time() <= deadline + SUBMIT_GRACE_SECONDS)


def get_test_by_id(test_id):
    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT * FROM tests WHERE test_id = %s LIMIT 1", (test_id,))
            return cur.fetchone()
    finally:
        release_conn(conn)


def get_result_by_id(result_id):
    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT * FROM results WHERE results_id = %s LIMIT 1", (result_id,))
            return cur.fetchone()
    finally:
        release_conn(conn)


# ---------------- Routes ----------------

@app.route('/')
def home():
    return render_template('home.html')


@app.route('/auth/sign-up', methods=["GET", "POST"])
def sign_up():
    reset_session()

    if request.method == "POST":
        input_name = request.form.get("input_name")
        input_email = request.form.get("input_email")
        input_password = request.form.get("input_password")
        input_roll_no = request.form.get("input_roll_no")
        input_semester = request.form.get("input_semester")
        input_dob = request.form.get("input_dob")
        input_branch = request.form.get("input_branch")
        input_phone = request.form.get("input_phone")
        input_gender = request.form.get("input_gender")

        if not all([input_email, input_password, input_gender, input_name,
                    input_roll_no, input_semester, input_dob, input_branch, input_phone]):
            flash("All fields are required!", "error")
            return redirect(url_for("sign_up"))

        if not re.match(EMAIL_REGEX, input_email):
            flash("Invalid email format!", "error")
            return redirect(url_for("sign_up"))

        if not re.match(PHONE_REGEX, input_phone):
            flash("Invalid phone format!", "error")
            return redirect(url_for("sign_up"))

        if get_student_by_email(input_email):
            flash("Email already exists!", "error")
            return redirect(url_for("sign_up"))

        if get_student_by_roll_no(input_roll_no):
            flash("Roll number already exists!", "error")
            return redirect(url_for("sign_up"))

        try:
            datetime.strptime(input_dob, "%Y-%m-%d")
        except ValueError:
            flash("Invalid date format for DOB! Use YYYY-MM-DD.", "error")
            return redirect(url_for("sign_up"))

        student_id = str(uuid.uuid4().hex)
        password_hash = generate_password_hash(input_password)

        conn = get_conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """INSERT INTO students 
                       (student_id, student_name, student_email, student_password,
                        student_roll_no, student_phone, student_gender, student_semester,
                        student_dob, student_branch, created_at)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                    (student_id, input_name, input_email, password_hash,
                     input_roll_no, input_phone, input_gender, input_semester,
                     input_dob, input_branch, datetime.now())
                )
            conn.commit()
        except Exception:
            undo(conn)
            app.logger.exception("Error creating account")
            flash("Something went wrong. Please try again.", "error")
            return redirect(url_for("sign_up"))
        finally:
            release_conn(conn)

        return redirect(url_for("log_in"))

    return render_template('/auth/sign-up.html')


@app.route('/auth/log-in', methods=["GET", "POST"])
def log_in():
    reset_session()

    if request.method == "POST":
        input_roll_no = request.form.get("input_roll_no")
        input_password = request.form.get("input_password")

        if not input_password or not input_roll_no:
            flash("All fields are required!", "error")
            return redirect(url_for("log_in"))

        student = get_student_by_roll_no(input_roll_no)

        if student and password_matches(student["student_password"], input_password):
            session["student_id"] = student["student_id"]
            session["student_name"] = student["student_name"]
            session["student_email"] = student["student_email"]
            session["student_roll_no"] = student["student_roll_no"]
            session["student_phone"] = student["student_phone"]
            session["student_gender"] = student["student_gender"]
            session["student_semester"] = student["student_semester"]
            session["student_dob"] = student["student_dob"]
            session["student_branch"] = student["student_branch"]
            session["logged_in"] = True

            return redirect(url_for("home"))
        else:
            flash("Incorrect roll number or password!", "error")
            return redirect(url_for("log_in"))

    return render_template('/auth/log-in.html')


@app.route('/admin/auth/confirm', methods=["GET", "POST"])
def admin_confirm():
    reset_session()

    if request.method == "POST":
        password = request.form.get("password")
        admin = request.form.get("admin")

        if not password or not admin:
            flash("All fields are required!", "error")
            return redirect(url_for("admin_confirm"))

        name_ok = hmac.compare_digest(admin.encode(), ADMIN_USERNAME.encode())
        password_ok = hmac.compare_digest(password.encode(), ADMIN_PASSWORD.encode())
        if name_ok and password_ok:
            session["is_admin"] = True
            return redirect(url_for("admin_log_in"))
        else:
            flash("Incorrect administrator and password!", "error")
            return redirect(url_for("admin_confirm"))

    return render_template('/admin/auth/confirm.html')


@app.route('/admin/auth/log-in', methods=["GET", "POST"])
@admin_required
def admin_log_in():
    reset_session()
    session["is_admin"] = True

    if request.method == "POST":
        course_name = request.form.get("course_name")
        course_branch = request.form.get("course_branch")
        course_semester = request.form.get("course_semester")

        if not all([course_name, course_semester, course_branch]):
            flash("All fields are required!", "error")
            return redirect(url_for("admin_log_in"))

        course = get_course_by_name_branch_semester(course_name, course_branch, course_semester)

        if course:
            session["course_code"] = course["course_code"]
            session["course_name"] = course["course_name"]
            session["course_branch"] = course["course_branch"]
            session["course_semester"] = course["course_semester"]
            session["course_id"] = course["course_id"]
            return redirect(url_for("create_test"))
        else:
            flash("Incorrect combination!", "error")
            return redirect(url_for("admin_log_in"))

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT DISTINCT course_code FROM courses ORDER BY course_code")
            unique_codes = [row[0] for row in cur.fetchall()]
            
            cur.execute("SELECT DISTINCT course_name FROM courses ORDER BY course_name")
            unique_names = [row[0] for row in cur.fetchall()]

            cur.execute("SELECT DISTINCT course_branch FROM courses ORDER BY course_branch")
            unique_branches = [row[0] for row in cur.fetchall()]

            cur.execute("SELECT DISTINCT course_semester FROM courses ORDER BY course_semester")
            unique_semesters = [row[0] for row in cur.fetchall()]
    finally:
        release_conn(conn)

    return render_template(
        '/admin/auth/log-in.html',
        unique_codes=unique_codes,
        unique_names=unique_names,
        unique_branches=unique_branches,
        unique_semesters=unique_semesters
    )


@app.route('/admin/auth/sign-up', methods=["GET", "POST"])
@admin_required
def admin_sign_up():
    reset_session()
    session["is_admin"] = True

    if request.method == "POST":
        course_name = request.form.get("course_name")
        course_code = request.form.get("course_code")
        course_branch = request.form.get("course_branch")
        course_semester = request.form.get("course_semester")

        if not all([course_name, course_code, course_branch, course_semester]):
            flash("All fields are required!", "error")
            return redirect(url_for("admin_sign_up"))

        existing_course = get_course_by_code_branch_semester(course_code, course_branch, course_semester)
        if existing_course:
            flash("Course with this combination already exists!", "error")
            return redirect(url_for("admin_sign_up"))

        course_id = str(uuid.uuid4().hex)

        conn = get_conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """INSERT INTO courses 
                       (course_id, course_name, course_code, course_branch, course_semester, created_at)
                       VALUES (%s, %s, %s, %s, %s, %s)""",
                    (course_id, course_name, course_code, course_branch, course_semester, datetime.now())
                )
            conn.commit()
        except Exception:
            undo(conn)
            app.logger.exception("Error creating course")
            flash("Something went wrong. Please try again.", "error")
            return redirect(url_for("admin_sign_up"))
        finally:
            release_conn(conn)

        return redirect(url_for("admin_log_in"))

    return render_template('/admin/auth/sign-up.html')


@app.route('/profile', methods=["GET", "POST"])
def profile():
    if 'student_id' not in session:
        flash("Please log in first", "error")
        return redirect(url_for('log_in'))

    if request.method == "POST":
        input_name = request.form.get("input_name")
        input_phone = request.form.get("input_phone")
        input_dob = request.form.get("input_dob")
        input_semester = request.form.get("input_semester")
        input_gender = request.form.get("input_gender")

        if not all([input_name, input_phone, input_dob, input_semester, input_gender]):
            flash("All fields are required!", "error")
            return redirect(url_for("profile"))

        if not re.match(PHONE_REGEX, input_phone):
            flash("Invalid phone number! Must be 10-15 digits without country code.", "error")
            return redirect(url_for("profile"))

        try:
            datetime.strptime(input_dob, "%Y-%m-%d")
        except ValueError:
            flash("Invalid date format! Use YYYY-MM-DD.", "error")
            return redirect(url_for("profile"))

        conn = get_conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """UPDATE students 
                       SET student_name = %s, student_phone = %s, student_dob = %s,
                           student_gender = %s, student_semester = %s
                       WHERE student_id = %s""",
                    (input_name, input_phone, input_dob, input_gender, input_semester, session['student_id'])
                )
            conn.commit()

            session['student_name'] = input_name
            session['student_phone'] = input_phone
            session['student_dob'] = input_dob
            session['student_gender'] = input_gender
            session['student_semester'] = input_semester

            flash("Profile updated successfully!", "success")
        except Exception:
            undo(conn)
            app.logger.exception("Error updating profile")
            flash("Something went wrong. Please try again.", "error")
        finally:
            release_conn(conn)

        return redirect(url_for("profile"))

    return render_template('profile.html')


@app.route('/leaderboards')
def leaderboard():
    branch = session.get("student_branch") or session.get("course_branch")
    semester = session.get("student_semester") or session.get("course_semester")

    if session.get("is_admin") and not branch:
        flash("Choose a course first", "error")
        return redirect(url_for("admin_log_in"))

    if not branch or not semester:
        flash("You need to log in first!", "error")
        return redirect(url_for("log_in"))

    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                # Only the best attempt at each test counts, so retakes can't add up.
                """SELECT s.student_name,
                          best.roll_no AS student_roll_no,
                          SUM(best.score) AS total_score
                   FROM (SELECT roll_no, MAX(score) AS score
                         FROM results
                         WHERE course_branch = ANY(%s) AND course_semester = ANY(%s)
                         GROUP BY roll_no, course_code, test_name) best
                   JOIN students s ON s.student_roll_no = best.roll_no
                   GROUP BY best.roll_no, s.student_name
                   ORDER BY total_score DESC
                   LIMIT 3""",
                (branch_spellings(branch), semester_spellings(semester))
            )
            top_students = cur.fetchall()
    finally:
        release_conn(conn)

    return render_template('leaderboards.html', top_students=top_students)


@app.route('/tests/lectures')
def lectures():
    branch = session.get("course_branch") or session.get("student_branch")
    semester = session.get("course_semester") or session.get("student_semester")

    if not branch or not semester:
        if session.get("is_admin"):
            flash("Choose a course first", "error")
            return redirect(url_for("admin_log_in"))
        # The page asks visitors to log in.
        return render_template('/tests/lectures.html', lectures=[])

    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                "SELECT * FROM tests WHERE course_branch = ANY(%s) AND course_semester = ANY(%s)",
                (branch_spellings(branch), semester_spellings(semester))
            )
            lectures = sorted(cur.fetchall(), key=test_order)
    finally:
        release_conn(conn)

    return render_template('/tests/lectures.html', lectures=lectures)


@app.route('/tests/start-test/<test_id>', methods=["GET", "POST"])
def start_test(test_id):
    # Administrators can preview a test, but only students can submit one.
    if "student_id" not in session:
        if not session.get("is_admin"):
            flash("Please log in first", "error")
            return redirect(url_for("log_in"))
        if request.method == "POST":
            flash("Only students can submit a test", "error")
            return redirect(url_for("lectures"))

    test = get_test_by_id(test_id)

    if not test:
        flash("Test not found!", "error")
        return redirect(url_for("lectures"))

    if "student_id" in session and not (
        test["course_branch"] in branch_spellings(session["student_branch"])
        and test["course_semester"] in semester_spellings(session["student_semester"])
    ):
        flash("That test isn't for your branch and semester", "error")
        return redirect(url_for("lectures"))

    if request.method == "POST" and not submitted_in_time(request.form.get("attempt"), test_id):
        flash("Time was up before this test was submitted, so it wasn't saved", "error")
        return redirect(url_for("lectures"))

    questions = test.get("questions", [])

    if isinstance(questions, str):
        questions = json.loads(questions)

    questions = [with_lettered_options(question) for question in questions]
    if "student_id" in session:
        # Each student gets their own order. The secret key keeps it unpredictable.
        seed = f"{app.secret_key}:{session['student_id']}:{test_id}"
        questions = [shuffle_options(question, f"{seed}:{i}") for i, question in enumerate(questions)]

    if request.method == "POST":
        score = 0
        total_questions = len(questions)
        user_answers = []

        for i, question in enumerate(questions, start=1):
            selected_answer = request.form.get(f"question_{i}")
            correct_answer = question.get('correct_answer', '').lower()
            is_correct = False

            # Compare the text, because some questions repeat the same option.
            selected_text = option_text(question, selected_answer)
            if selected_text and selected_text == option_text(question, correct_answer):
                score += 1
                is_correct = True
                correct_answer = selected_answer

            user_answers.append({
                "question_text": question.get('question', ''),
                "option_a": question.get('options_a', ''),
                "option_b": question.get('options_b', ''),
                "option_c": question.get('options_c', ''),
                "option_d": question.get('options_d', ''),
                "correct_option": correct_answer,
                "selected_answer": selected_answer,
                "is_correct": is_correct
            })

        current_date = datetime.now().strftime("%d/%m/%Y")
        results_id = str(uuid.uuid4().hex)

        conn = get_conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """INSERT INTO results 
                       (results_id, course_name, course_code, course_semester, course_branch,
                        test_name, roll_no, score, total_questions, result,
                        user_answers, submission_date, submitted_at)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                    (results_id,
                     test.get("course_name"),
                     test.get("course_code"),
                     test.get("course_semester"),
                     session.get("student_branch"),
                     test.get("test_name"),
                     session.get("student_roll_no"),
                     score,
                     total_questions,
                     f"{score}/{total_questions}",
                     Json(user_answers),
                     current_date,
                     datetime.now())
                )
            conn.commit()
        except Exception:
            undo(conn)
            app.logger.exception("Error saving result")
            flash("Something went wrong. Please try again.", "error")
            return redirect(url_for("lectures"))
        finally:
            release_conn(conn)

        # The next attempt gets its full time.
        session["deadlines"] = {key: end for key, end in session.get("deadlines", {}).items() if key != test_id}

        flash("Test submitted successfully!", "success")
        return redirect(url_for("view_results", test_id=test_id, result_id=results_id))

    seconds_left = duration_minutes(test.get("test_duration")) * 60
    attempt = ""
    if "student_id" in session:
        deadline = attempt_deadline(test)
        seconds_left = max(0, deadline - int(time.time()))
        attempt = attempt_signer.dumps([session["student_id"], test_id, deadline])

    page = make_response(render_template('/tests/start-test.html', test=test, questions=questions,
                                         seconds_left=seconds_left, attempt=attempt))
    # A saved copy of the page would show the wrong time left.
    page.headers["Cache-Control"] = "no-store"
    return page


@app.route('/tests/view-results/<test_id>/<result_id>', methods=["GET", "POST"])
@student_required
def view_results(test_id, result_id):
    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """SELECT * FROM results 
                   WHERE roll_no = %s AND results_id = %s""",
                (session["student_roll_no"], result_id)
            )
            user_results = cur.fetchall()
    finally:
        release_conn(conn)

    test = get_test_by_id(test_id)
    results = []

    for result in user_results:
        user_answers = result.get("user_answers", [])
        if isinstance(user_answers, str):
            try:
                user_answers = json.loads(user_answers)
            except json.JSONDecodeError:
                user_answers = []

        result_dict = {
            "id": result["results_id"],
            "course_name": result.get("course_name"),
            "course_code": result.get("course_code"),
            "course_semester": result.get("course_semester"),
            "course_branch": result.get("course_branch"),
            "test_name": result.get("test_name"),
            "roll_no": result.get("roll_no"),
            "score": result.get("score"),
            "total_questions": result.get("total_questions"),
            "result": result.get("result"),
            "submission_date": result.get("submission_date"),
            "user_answers": user_answers
        }
        results.append(result_dict)

    return render_template('/tests/view-results.html', results=results, test=test)


@app.route('/admin/create/create-test', methods=["GET", "POST"])
@admin_required
def create_test():
    if 'course_id' not in session:
        flash("Choose a course first", "error")
        return redirect(url_for('admin_log_in'))

    if request.method == "POST":
        test_name = request.form.get("test_name")
        test_description = request.form.get("test_description")
        test_duration = request.form.get("test_duration")

        if not all([test_name, test_description, test_duration]):
            flash("All fields are required!", "error")
            return redirect(url_for("create_test"))

        if not re.fullmatch(r"[1-9][0-9]{0,3}", test_duration):
            flash("Test duration must be a whole number of minutes!", "error")
            return redirect(url_for("create_test"))

        if 'questions_json' not in request.files:
            flash("No JSON file uploaded!", "error")
            return redirect(url_for("create_test"))

        json_file = request.files['questions_json']

        if json_file.filename == '':
            flash("No file selected!", "error")
            return redirect(url_for("create_test"))

        try:
            questions_data = json.load(json_file)
        except ValueError:  # not JSON, or not readable as text
            flash("Invalid JSON file!", "error")
            return redirect(url_for("create_test"))

        if not isinstance(questions_data, dict) or "questions" not in questions_data:
            flash("Invalid JSON structure: Missing 'questions' field!", "error")
            return redirect(url_for("create_test"))

        problem = questions_problem(questions_data["questions"])
        if problem:
            flash(problem, "error")
            return redirect(url_for("create_test"))

        test_id = str(uuid.uuid4().hex)

        conn = get_conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """INSERT INTO tests 
                       (test_id, test_name, test_description, course_name, course_code,
                        course_semester, course_branch, questions, created_at, test_duration, created_timestamp)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                    (test_id,
                     test_name,
                     test_description,
                     session.get("course_name"),
                     session.get("course_code"),
                     full_semester(session.get("course_semester")),
                     full_branch(session.get("course_branch")),
                     Json(questions_data["questions"]),
                     datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                     test_duration,
                     datetime.now())
                )
            conn.commit()
        except Exception:
            undo(conn)
            app.logger.exception("Error creating test")
            flash("Something went wrong. Please try again.", "error")
            return redirect(url_for("create_test"))
        finally:
            release_conn(conn)

        flash("Test created successfully!", "success")
        return redirect(url_for("create_test"))

    return render_template('/admin/create/create-test.html')


@app.route('/delete_test/<test_id>', methods=['DELETE'])
@admin_required
def delete_test(test_id):
    test = get_test_by_id(test_id)
    if not test:
        return {"error": "Test not found"}, 404

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            # Results don't store the test's ID, so match them on what they do store
            cur.execute(
                """DELETE FROM results
                   WHERE test_name = %s AND course_code = %s
                     AND course_branch = ANY(%s) AND course_semester = ANY(%s)""",
                (test["test_name"], test["course_code"],
                 branch_spellings(test["course_branch"]), semester_spellings(test["course_semester"]))
            )
            # Then delete the test
            cur.execute("DELETE FROM tests WHERE test_id = %s", (test_id,))
        conn.commit()
    except Exception:
        undo(conn)
        app.logger.exception("Error deleting test")
        return {"error": "Something went wrong. Please try again."}, 500
    finally:
        release_conn(conn)

    return {"redirect": url_for('lectures')}, 200


if __name__ == '__main__':
    app.run(debug=DEBUG)