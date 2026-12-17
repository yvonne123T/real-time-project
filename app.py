import os
import threading
import time
from functools import wraps

from dotenv import load_dotenv
from flask import Flask, render_template, request, redirect, url_for, session, flash
from flask_socketio import SocketIO, join_room, leave_room, emit
from supabase import create_client, ClientOptions
from werkzeug.middleware.proxy_fix import ProxyFix

load_dotenv()

SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_KEY = os.getenv("SUPABASE_KEY")
if not SUPABASE_URL or not SUPABASE_KEY:
    raise SystemExit("Missing SUPABASE_URL or SUPABASE_KEY. Check your .env file.")

app = Flask(__name__)
app.config["SECRET_KEY"] = os.getenv("SECRET_KEY", "change-this-secret")
# Render sits in front of the app: trust its headers so links use https and the real host
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
app.config["MAX_CONTENT_LENGTH"] = 3 * 1024 * 1024  # biggest allowed upload
socketio = SocketIO(app, async_mode="threading", cors_allowed_origins="*")


def sb():
    """A fresh Supabase client for each request, so users never share a login."""
    return create_client(SUPABASE_URL, SUPABASE_KEY, options=ClientOptions(flow_type="implicit"))


def error_text(e):
    return getattr(e, "message", None) or str(e)


def login_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        if "user_id" not in session:
            flash("Please log in first.", "error")
            return redirect(url_for("login"))
        return view(*args, **kwargs)
    return wrapper


def start_session(res):
    user = res.user
    session.clear()
    session["user_id"] = user.id
    session["email"] = user.email
    session["full_name"] = (user.user_metadata or {}).get("full_name") or user.email
    session["access_token"] = res.session.access_token
    session["refresh_token"] = res.session.refresh_token


def user_client():
    """Supabase client that acts as the logged-in user (so the security rules apply)."""
    try:
        client = sb()
        res = client.auth.set_session(session["access_token"], session["refresh_token"])
        token = res.session.access_token
        session["access_token"] = token
        session["refresh_token"] = res.session.refresh_token
        client.postgrest.auth(token)
        return client
    except Exception as e:
        print("Session error:", error_text(e))
        return None


def expired():
    session.clear()
    flash("Your session expired. Please log in again.", "error")
    return redirect(url_for("login"))


@app.route("/")
def home():
    return redirect(url_for("dashboard" if "user_id" in session else "login"))


@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "GET":
        return render_template("auth.html", tab="register")

    full_name = request.form.get("full_name", "").strip()
    email = request.form.get("email", "").strip().lower()
    password = request.form.get("password", "")

    if not full_name or not email:
        flash("Please enter your full name and email.", "error")
    elif len(password) < 8:
        flash("Password must be at least 8 characters.", "error")
    else:
        try:
            res = sb().auth.sign_up({
                "email": email,
                "password": password,
                "options": {"data": {"full_name": full_name}},
            })
            if res.session:
                start_session(res)
                flash("Account created. Welcome!", "success")
                return redirect(url_for("dashboard"))
            flash("Account created. Check your email to confirm it, then log in.", "success")
            return redirect(url_for("login"))
        except Exception as e:
            flash(error_text(e), "error")

    return render_template("auth.html", tab="register", full_name=full_name, email=email)


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "GET":
        if "user_id" in session:
            return redirect(url_for("dashboard"))
        return render_template("auth.html", tab="login")

    email = request.form.get("email", "").strip().lower()
    password = request.form.get("password", "")
    try:
        res = sb().auth.sign_in_with_password({"email": email, "password": password})
        start_session(res)
        return redirect(url_for("dashboard"))
    except Exception as e:
        flash(error_text(e), "error")
        return render_template("auth.html", tab="login", email=email)


@app.route("/logout")
def logout():
    session.clear()
    flash("You have been logged out.", "success")
    return redirect(url_for("login"))


@app.route("/forgot", methods=["GET", "POST"])
def forgot():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        try:
            sb().auth.reset_password_for_email(
                email, {"redirect_to": url_for("reset_password", _external=True)}
            )
        except Exception as e:
            print("Reset email error:", error_text(e))
        # Same message either way, so nobody can find out which emails exist
        flash("If that email has an account, a reset link has been sent.", "success")
        return redirect(url_for("forgot"))
    return render_template("forgot.html")


@app.route("/reset-password")
def reset_password():
    # The reset link from the email opens this page; the browser sets the new password
    return render_template("reset.html", supabase_url=SUPABASE_URL, supabase_key=SUPABASE_KEY)


@app.route("/dashboard")
@login_required
def dashboard():
    client = user_client()
    if client is None:
        return expired()
    my_rooms, available, recent = [], [], []
    try:
        mine = (
            client.table("room_members")
            .select("rooms(id, name, description, type)")
            .eq("user_id", session["user_id"])
            .execute()
        )
        my_rooms = [row["rooms"] for row in mine.data if row.get("rooms")]
        my_ids = [r["id"] for r in my_rooms]

        public = (
            client.table("rooms")
            .select("id, name, description, type")
            .eq("type", "public")
            .order("created_at", desc=True)
            .execute()
        )
        available = [r for r in public.data if r["id"] not in my_ids]

        # Recent conversations: the latest message of each joined room
        if my_ids:
            latest = (
                client.table("messages")
                .select("room_id, user_id, content, created_at, profiles(full_name)")
                .in_("room_id", my_ids)
                .order("created_at", desc=True)
                .limit(200)
                .execute()
            )
            names = {r["id"]: r["name"] for r in my_rooms}
            seen = set()
            for m in latest.data:
                if m["room_id"] in seen:
                    continue
                seen.add(m["room_id"])
                sender = "You" if m["user_id"] == session["user_id"] else (
                    (m.get("profiles") or {}).get("full_name") or "Someone"
                )
                recent.append({
                    "room_id": m["room_id"],
                    "room_name": names.get(m["room_id"], "Room"),
                    "sender": sender,
                    "content": m["content"],
                    "created_at": m["created_at"],
                })
                if len(recent) == 5:
                    break
    except Exception as e:
        flash(error_text(e), "error")
    return render_template(
        "dashboard.html", my_rooms=my_rooms, available=available, recent=recent
    )


@app.route("/rooms/new", methods=["GET", "POST"])
@login_required
def new_room():
    if request.method == "GET":
        return render_template("new_room.html")

    name = request.form.get("name", "").strip()
    description = request.form.get("description", "").strip()
    room_type = request.form.get("type", "public")

    if not name or len(name) > 60:
        flash("Room name is required (maximum 60 characters).", "error")
    elif room_type not in ("public", "private"):
        flash("Choose public or private.", "error")
    else:
        client = user_client()
        if client is None:
            return expired()
        try:
            res = client.table("rooms").insert(
                {"name": name, "description": description, "type": room_type}
            ).execute()
            flash(f'Room "{name}" created.', "success")
            return redirect(url_for("room", room_id=res.data[0]["id"]))
        except Exception as e:
            flash(error_text(e), "error")

    return render_template("new_room.html", name=name, description=description, type=room_type)


@app.route("/rooms/<room_id>")
@login_required
def room(room_id):
    client = user_client()
    if client is None:
        return expired()
    try:
        found = client.table("rooms").select("*").eq("id", room_id).execute()
        if not found.data:
            flash("That room does not exist, or you do not have access to it.", "error")
            return redirect(url_for("dashboard"))
        member = (
            client.table("room_members").select("user_id")
            .eq("room_id", room_id).eq("user_id", session["user_id"]).execute()
        )
        count = client.table("room_members").select("user_id", count="exact").eq("room_id", room_id).execute()
    except Exception as e:
        flash(error_text(e), "error")
        return redirect(url_for("dashboard"))
    return render_template(
        "room.html", room=found.data[0], is_member=bool(member.data), member_count=count.count
    )


@app.route("/rooms/<room_id>/join", methods=["POST"])
@login_required
def join_room_route(room_id):
    client = user_client()
    if client is None:
        return expired()
    try:
        client.table("room_members").insert(
            {"room_id": room_id, "user_id": session["user_id"]}
        ).execute()
        flash("You joined the room.", "success")
    except Exception as e:
        flash(error_text(e), "error")
    return redirect(url_for("room", room_id=room_id))


@app.route("/rooms/<room_id>/leave", methods=["POST"])
@login_required
def leave_room_route(room_id):
    client = user_client()
    if client is None:
        return expired()
    try:
        client.table("room_members").delete().eq("room_id", room_id).eq(
            "user_id", session["user_id"]
        ).execute()
        flash("You left the room.", "success")
    except Exception as e:
        flash(error_text(e), "error")
    return redirect(url_for("dashboard"))



# ---------------------------------------------------------------------------
# PROFILE
# ---------------------------------------------------------------------------
MAX_AVATAR_BYTES = 2 * 1024 * 1024


def detect_image(data):
    """Check the real file type from its first bytes, not from its name."""
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


@app.errorhandler(413)
def too_large(_e):
    flash("That file is too large. Please choose an image under 2 MB.", "error")
    return redirect(url_for("profile"))


@app.route("/profile")
@login_required
def profile():
    client = user_client()
    if client is None:
        return expired()
    info = {"full_name": session.get("full_name", ""), "avatar_url": None}
    my_rooms = []
    try:
        found = (
            client.table("profiles").select("full_name, avatar_url")
            .eq("id", session["user_id"]).execute()
        )
        if found.data:
            info = found.data[0]
        mine = (
            client.table("room_members")
            .select("rooms(id, name, description, type)")
            .eq("user_id", session["user_id"])
            .execute()
        )
        my_rooms = [row["rooms"] for row in mine.data if row.get("rooms")]
    except Exception as e:
        flash(error_text(e), "error")
    return render_template("profile.html", info=info, my_rooms=my_rooms)


@app.route("/profile/name", methods=["POST"])
@login_required
def update_name():
    name = request.form.get("full_name", "").strip()
    if not name or len(name) > 80:
        flash("Please enter your name (maximum 80 characters).", "error")
        return redirect(url_for("profile"))
    client = user_client()
    if client is None:
        return expired()
    try:
        client.table("profiles").update({"full_name": name}).eq("id", session["user_id"]).execute()
        client.auth.update_user({"data": {"full_name": name}})
        session["full_name"] = name
        flash("Your name has been updated.", "success")
    except Exception as e:
        flash(error_text(e), "error")
    return redirect(url_for("profile"))


@app.route("/profile/avatar", methods=["POST"])
@login_required
def update_avatar():
    file = request.files.get("avatar")
    if not file or not file.filename:
        flash("Please choose an image first.", "error")
        return redirect(url_for("profile"))
    data = file.read()
    if len(data) > MAX_AVATAR_BYTES:
        flash("That file is too large. Please choose an image under 2 MB.", "error")
        return redirect(url_for("profile"))
    mime = detect_image(data)
    if not mime:
        flash("Please upload a JPG, PNG or WEBP image.", "error")
        return redirect(url_for("profile"))

    client = user_client()
    if client is None:
        return expired()
    path = f"{session['user_id']}/avatar"
    try:
        client.storage.from_("avatars").upload(path, data, {"content-type": mime, "upsert": "true"})
        url = f"{SUPABASE_URL.rstrip('/')}/storage/v1/object/public/avatars/{path}?v={int(time.time())}"
        client.table("profiles").update({"avatar_url": url}).eq("id", session["user_id"]).execute()
        flash("Your profile picture has been updated.", "success")
    except Exception as e:
        flash(error_text(e), "error")
    return redirect(url_for("profile"))


@app.route("/profile/password", methods=["POST"])
@login_required
def update_password():
    current = request.form.get("current_password", "")
    new = request.form.get("new_password", "")
    if len(new) < 8:
        flash("The new password must be at least 8 characters.", "error")
        return redirect(url_for("profile"))
    try:  # confirm the current password first
        sb().auth.sign_in_with_password({"email": session["email"], "password": current})
    except Exception:
        flash("Your current password is incorrect.", "error")
        return redirect(url_for("profile"))
    client = user_client()
    if client is None:
        return expired()
    try:
        client.auth.update_user({"password": new})
        flash("Your password has been changed.", "success")
    except Exception as e:
        flash(error_text(e), "error")
    return redirect(url_for("profile"))


# ---------------------------------------------------------------------------
# LIVE CHAT (Socket.IO)
# ---------------------------------------------------------------------------
online = {}       # room_id -> {user_id: {"name": str, "sids": set()}}
sid_info = {}     # socket id -> (room_id, user_id)
online_lock = threading.Lock()


def socket_client():
    """Database client for live-chat events, acting as the logged-in user."""
    client = sb()
    client.postgrest.auth(session["access_token"])
    return client


def friendly(e):
    text = error_text(e)
    if "JWT" in text and "expired" in text.lower():
        return "Your session expired. Please reload the page."
    return text


def presence_list(room_id):
    with online_lock:
        users = [
            {"user_id": uid, "full_name": info["name"]}
            for uid, info in online.get(room_id, {}).items()
        ]
    return sorted(users, key=lambda u: u["full_name"].lower())


def format_message(row):
    profile = row.get("profiles") or {}
    return {
        "id": row["id"],
        "user_id": row["user_id"],
        "full_name": profile.get("full_name") or "Unknown",
        "content": row["content"],
        "created_at": row["created_at"],
    }


def remove_sid(sid):
    with online_lock:
        info = sid_info.pop(sid, None)
        if not info:
            return None
        room_id, user_id = info
        users = online.get(room_id, {})
        user = users.get(user_id)
        if user:
            user["sids"].discard(sid)
            if not user["sids"]:
                users.pop(user_id, None)
        if not users:
            online.pop(room_id, None)
    return room_id


@socketio.on("connect")
def on_connect():
    if "user_id" not in session:
        return False  # not logged in: refuse the connection


@socketio.on("join_chat")
def on_join_chat(data):
    room_id = str((data or {}).get("room_id", ""))
    try:
        client = socket_client()
        member = (
            client.table("room_members").select("user_id")
            .eq("room_id", room_id).eq("user_id", session["user_id"]).execute()
        )
        if not member.data:
            emit("chat_error", {"message": "You are not a member of this room."})
            return
        history = (
            client.table("messages")
            .select("id, user_id, content, created_at, profiles(full_name)")
            .eq("room_id", room_id)
            .order("created_at", desc=True)
            .limit(50)
            .execute()
        )
    except Exception as e:
        emit("chat_error", {"message": friendly(e)})
        return

    previous = remove_sid(request.sid)
    if previous and previous != room_id:
        leave_room(previous)
        emit("presence", presence_list(previous), to=previous)

    join_room(room_id)
    with online_lock:
        users = online.setdefault(room_id, {})
        user = users.setdefault(
            session["user_id"], {"name": session.get("full_name", ""), "sids": set()}
        )
        user["sids"].add(request.sid)
        sid_info[request.sid] = (room_id, session["user_id"])

    emit("history", [format_message(r) for r in reversed(history.data)])
    emit("presence", presence_list(room_id), to=room_id)


@socketio.on("send_message")
def on_send_message(data):
    info = sid_info.get(request.sid)
    if not info:
        emit("chat_error", {"message": "Please reload the page and join the room again."})
        return
    content = str((data or {}).get("content", "")).strip()
    if not content:
        return
    if len(content) > 2000:
        emit("chat_error", {"message": "Message is too long (maximum 2000 characters)."})
        return

    room_id = info[0]
    try:
        saved = socket_client().table("messages").insert(
            {"room_id": room_id, "content": content}
        ).execute()
    except Exception as e:
        emit("chat_error", {"message": friendly(e)})
        return

    row = saved.data[0]
    row["profiles"] = {"full_name": session.get("full_name", "")}
    emit("new_message", format_message(row), to=room_id)


@socketio.on("disconnect")
def on_disconnect():
    room_id = remove_sid(request.sid)
    if room_id:
        emit("presence", presence_list(room_id), to=room_id)


if __name__ == "__main__":
    socketio.run(app, debug=True, allow_unsafe_werkzeug=True)
