from flask import Blueprint, render_template, redirect, url_for, flash, request
from flask_login import login_required, current_user
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models.job import Job
from app.models.recipient import RecipientList, Recipient
from app.services import csv_import

recipients_bp = Blueprint("recipients", __name__)

ACTIVE_JOB_STATUSES = ("pending", "queued", "sending", "paused")


def _delete_jobs_safely(jobs):
    """
    Deletes every job in `jobs`. A job's own send_logs/job_allocations cascade
    at the database level (ondelete=CASCADE), but a follow-up's parent_job_id
    does not, so a parent must never be deleted while a follow-up still
    points to it. A follow-up's parent always has a smaller id (it's always
    an earlier job), so deleting from the highest id down is always safe.
    """
    for job in sorted(jobs, key=lambda j: j.id, reverse=True):
        db.session.delete(job)
        # A flush per job, not one batched at the end: SQLAlchemy reorders a
        # same-table DELETE batch for its own efficiency, so queuing every
        # delete() first and flushing once would lose this ordering.
        db.session.flush()


def _mapping_from_form():
    return {
        key[len("map__"):]: value
        for key, value in request.form.items()
        if key.startswith("map__")
    }


@recipients_bp.route("/")
@login_required
def list_recipients():
    lists = RecipientList.query.order_by(RecipientList.created_at.desc()).all()
    return render_template("recipients/list.html", lists=lists)


@recipients_bp.route("/upload", methods=["GET", "POST"])
@login_required
def upload():
    if request.method == "GET":
        return render_template("recipients/upload.html", stage="upload")

    # Stage 3: confirm — commit to DB.
    if request.form.get("confirm"):
        mapping = _mapping_from_form()
        upload_token = request.form["upload_token"]
        try:
            recipient_list = csv_import.commit_import(
                upload_token=upload_token,
                mapping=mapping,
                list_name=request.form.get("list_name", "Untitled list"),
                source_filename=request.form.get("source_filename", ""),
                uploaded_by_id=current_user.id,
            )
        except FileNotFoundError:
            flash("Upload expired. Please upload the file again.", "error")
            return redirect(url_for("recipients.upload"))

        flash(f"Recipient list '{recipient_list.name}' imported.", "success")
        return redirect(url_for("recipients.view_list", list_id=recipient_list.id))

    # Stage 2: mapping submitted — show validation preview.
    if request.form.get("upload_token"):
        mapping = _mapping_from_form()
        upload_token = request.form["upload_token"]
        if "email_address" not in mapping.values():
            flash("Map at least one column to Email address.", "error")
            columns_info = csv_import.read_columns(upload_token)
            return render_template(
                "recipients/upload.html",
                stage="map",
                upload_token=upload_token,
                source_filename=request.form.get("source_filename", ""),
                list_name=request.form.get("list_name", ""),
                guessed_mapping=mapping,
                **columns_info,
            )

        try:
            summary = csv_import.preview_import(upload_token, mapping)
        except FileNotFoundError:
            flash("Upload expired. Please upload the file again.", "error")
            return redirect(url_for("recipients.upload"))

        return render_template(
            "recipients/upload.html",
            stage="review",
            upload_token=upload_token,
            mapping=mapping,
            list_name=request.form.get("list_name", ""),
            source_filename=request.form.get("source_filename", ""),
            **summary,
        )

    # Stage 1: file submitted — detect columns.
    file = request.files.get("file")
    if not file or not file.filename:
        flash("Choose a CSV or XLSX file to upload.", "error")
        return render_template("recipients/upload.html", stage="upload")

    try:
        upload_token = csv_import.save_upload(file)
        columns_info = csv_import.read_columns(upload_token)
    except ValueError as exc:
        flash(str(exc), "error")
        return render_template("recipients/upload.html", stage="upload")

    default_name = file.filename.rsplit(".", 1)[0]
    return render_template(
        "recipients/upload.html",
        stage="map",
        upload_token=upload_token,
        source_filename=file.filename,
        list_name=default_name,
        guessed_mapping=csv_import.guess_mapping(columns_info["columns"]),
        **columns_info,
    )


@recipients_bp.route("/<int:list_id>")
@login_required
def view_list(list_id):
    recipient_list = db.get_or_404(RecipientList, list_id)
    page = request.args.get("page", 1, type=int)
    search = request.args.get("q", "").strip()

    query = Recipient.query.filter_by(list_id=list_id)
    if search:
        query = query.filter(Recipient.email_address.ilike(f"%{search}%"))

    pagination = query.order_by(Recipient.id).paginate(page=page, per_page=50, error_out=False)
    jobs = Job.query.filter_by(recipient_list_id=list_id).all()
    active_job = next((j for j in jobs if j.status in ACTIVE_JOB_STATUSES), None)
    return render_template(
        "recipients/detail.html",
        recipient_list=recipient_list,
        pagination=pagination,
        search=search,
        job_count=len(jobs),
        active_job=active_job,
    )


@recipients_bp.route("/<int:list_id>/delete", methods=["POST"])
@login_required
def delete_list(list_id):
    recipient_list = db.get_or_404(RecipientList, list_id)
    name = recipient_list.name

    job_count = Job.query.filter_by(recipient_list_id=recipient_list.id).count()
    if job_count:
        flash(
            f"Can't delete '{name}': it is used by {job_count} job(s) and their send history. "
            f"Open the list to permanently delete it along with that history, if you're sure.",
            "error",
        )
        return redirect(url_for("recipients.view_list", list_id=recipient_list.id))

    try:
        db.session.delete(recipient_list)
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        flash(f"Can't delete '{name}': it is still referenced by other records.", "error")
        return redirect(url_for("recipients.view_list", list_id=recipient_list.id))
    flash(f"Recipient list '{name}' deleted.", "success")
    return redirect(url_for("recipients.list_recipients"))


@recipients_bp.route("/<int:list_id>/delete-with-history", methods=["POST"])
@login_required
def delete_list_with_history(list_id):
    """
    The list's normal Delete is blocked once any job has used it, to protect
    quota history and the audit trail. This is the deliberate override: it
    also deletes every job built from this list (and, with it, their
    send_logs and job_allocations) so the list can go too.
    """
    recipient_list = db.get_or_404(RecipientList, list_id)
    name = recipient_list.name
    jobs = Job.query.filter_by(recipient_list_id=recipient_list.id).all()

    active = [j for j in jobs if j.status in ACTIVE_JOB_STATUSES]
    if active:
        flash(
            f"Can't delete '{name}': job '{active[0].name}' is still '{active[0].status}'. "
            f"Wait for it to finish, or cancel it, first.",
            "error",
        )
        return redirect(url_for("recipients.view_list", list_id=list_id))

    job_count = len(jobs)
    _delete_jobs_safely(jobs)
    # Committed separately, before the list: a job's send_logs reference both
    # the job (ondelete=CASCADE) and its recipients (no cascade there), so the
    # jobs must actually be gone first, or deleting the list's recipients in
    # the same flush can race the jobs' cascade and hit that FK.
    db.session.commit()

    db.session.delete(recipient_list)
    db.session.commit()
    flash(
        f"Recipient list '{name}' deleted, along with {job_count} job(s) and their send history.",
        "success",
    )
    return redirect(url_for("recipients.list_recipients"))
