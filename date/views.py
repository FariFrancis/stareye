import logging

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db.models import Max, Min, Q
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from . import services
from .forms import ProfileForm
from .image_utils import MAX_PHOTOS, process_upload
from .models import Match, Pass, ProfileImage, UserProfile

logger = logging.getLogger(__name__)


def _wants_json(request):
    return (
        "application/json" in request.headers.get("Accept", "")
        or request.headers.get("X-Requested-With") == "XMLHttpRequest"
    )


def _respond(request, ok, message, payload=None, status=200,
             redirect_to="feed", redirect_args=()):

    if _wants_json(request):
        body = dict(payload or {}) if ok else {"error": message}
        return JsonResponse(body, status=status)
    (messages.success if ok else messages.error)(request, message)
    return redirect(redirect_to, *redirect_args)


def home(request):
    return render(request, "home.html")


@login_required
def feed(request):
    me = services.get_profile(request.user)
    complete = me.is_complete()
    ranked = services.get_recommendations(me) if complete else []

    passed = set(Pass.objects.filter(passer=me).values_list("passed_id", flat=True))
    ranked = [
        item for item in ranked
        if (item["profile"] if isinstance(item, dict) else item.profile).pk not in passed
    ]

    return render(request, "feed.html", {
        "profile": me,
        "ranked": ranked,
        "profile_complete": complete,
    })

@login_required
def matches(request):
    me = services.get_profile(request.user)
    hidden = services.blocked_ids(me)
    rows = (
        Match.objects.filter(Q(matcher=me) | Q(matchee=me))
        .select_related("matcher__user", "matchee__user")
        .order_by("-matched_at")
    )

    incoming, outgoing, accepted = [], [], []
    for match in rows:
        other = match.matchee if match.matcher_id == me.pk else match.matcher
        if other.pk in hidden:
            continue
        entry = {"match": match, "other": other}
        if match.status == Match.ACCEPTED:
            accepted.append(entry)
        elif match.status == Match.PENDING:
            (incoming if match.matchee_id == me.pk else outgoing).append(entry)

    return render(request, "matches.html", {
        "incoming": incoming,
        "outgoing": outgoing,
        "accepted": accepted,
    })


@login_required
@require_POST
def create_match(request, user_id):
    me = services.get_profile(request.user)
    target = get_object_or_404(UserProfile, user__id=user_id)
    try:
        match, mutual = services.request_match(me, target)
    except services.MatchError as exc:
        return _respond(request, False, exc.message, status=exc.status)

    if mutual:
        return _respond(
            request, True, f"It's a match with {target.user.username}!",
            {"status": "accepted", "match_id": match.id}, redirect_to="matches",
        )
    return _respond(
        request, True, f"Request sent to {target.user.username}.",
        {"status": "match_created", "match_id": match.id}, status=201,
    )

@login_required
@require_POST
def pass_user(request, user_id):
    me = services.get_profile(request.user)
    target = get_object_or_404(UserProfile, user__id=user_id)
    if target.pk == me.pk:
        return _respond(request, False, "You can't pass on yourself.", status=400)
    Pass.objects.get_or_create(passer=me, passed=target)
    return _respond(
        request, True, f"You passed on {target.user.first_name or target.user.username}.",
        {"status": "passed"},
    )

def _respond_to_match(request, match_id, accept):
    me = services.get_profile(request.user)
    try:
        match = services.respond_to_match(me, match_id, accept)
    except services.MatchError as exc:
        return _respond(request, False, exc.message, status=exc.status,
                        redirect_to="matches")
    state = "accepted" if accept else "rejected"
    return _respond(request, True, f"Request {state}.",
                    {"status": state, "match_id": match.id}, redirect_to="matches")


@login_required
@require_POST
def accept_match(request, match_id):
    return _respond_to_match(request, match_id, accept=True)


@login_required
@require_POST
def reject_match(request, match_id):
    return _respond_to_match(request, match_id, accept=False)


@login_required
@require_POST
def block_user(request, user_id):
    me = services.get_profile(request.user)
    target = get_object_or_404(UserProfile, user__id=user_id)
    try:
        services.block_user(me, target)
    except services.MatchError as exc:
        return _respond(request, False, exc.message, status=exc.status)
    return _respond(request, True, f"You blocked {target.user.username}.",
                    {"status": "blocked", "user": target.user.username})


@login_required
@require_POST
def unblock_user(request, user_id):
    me = services.get_profile(request.user)
    target = get_object_or_404(UserProfile, user__id=user_id)
    services.unblock_user(me, target)
    return _respond(request, True, f"You unblocked {target.user.username}.",
                    {"status": "unblocked", "user": target.user.username},
                    redirect_to="profile-detail", redirect_args=(user_id,))


@login_required
def my_profile(request):
    return redirect("profile-detail", profile_id=request.user.id)


@login_required
def profile_detail(request, profile_id):
    profile = get_object_or_404(
        UserProfile.objects.select_related("user").prefetch_related("images"),
        user__id=profile_id,
    )
    me = services.get_profile(request.user)
    is_me = profile.pk == me.pk

    i_blocked = False
    if not is_me:
        i_blocked = services.has_blocked(me, profile)
        # Hide the profile from anyone who has been blocked by its owner.
        if services.is_blocked_between(me, profile) and not i_blocked:
            raise Http404

    return render(request, "profile_detail.html", {
        "profile": profile,
        "is_me": is_me,
        "i_blocked": i_blocked,
    })


@login_required
def edit_profile(request):
    profile = services.get_profile(request.user)
    form = ProfileForm(request.POST or None, instance=profile)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Profile saved.")
        return redirect("profile-detail", profile_id=request.user.id)
    return render(request, "profile_edit.html", {
        "form": form,
        "profile": profile,
        "max_photos": MAX_PHOTOS,
    })


@login_required
@require_POST
def upload_photos(request):
    profile = services.get_profile(request.user)
    files = request.FILES.getlist("photos")
    if not files:
        messages.error(request, "Choose at least one photo to upload.")
        return redirect("edit-profile")

    room = MAX_PHOTOS - profile.images.count()
    if room <= 0:
        messages.error(
            request, f"You can have up to {MAX_PHOTOS} photos. Delete one to add another."
        )
        return redirect("edit-profile")

    next_position = (profile.images.aggregate(top=Max("position"))["top"] or 0) + 1
    saved = 0
    problems = []
    for upload in files[:room]:
        try:
            processed = process_upload(upload)
        except ValidationError as exc:
            problems.append(f"{upload.name}: {exc.messages[0]}")
            continue
        try:
            ProfileImage.objects.create(user=profile, image=processed, position=next_position)
        except Exception:
            logger.exception("Photo upload to storage failed for profile %s", profile.pk)
            problems.append(f"{upload.name}: the upload failed, please try again.")
            continue
        next_position += 1
        saved += 1

    if len(files) > room:
        problems.append(f"Only {room} more photo(s) fit; the rest were skipped.")
    if saved:
        messages.success(request, f"Added {saved} photo{'s' if saved != 1 else ''}.")
    for problem in problems:
        messages.error(request, problem)
    return redirect("edit-profile")


@login_required
@require_POST
def delete_photo(request, photo_id):
    profile = services.get_profile(request.user)
    photo = get_object_or_404(ProfileImage, pk=photo_id, user=profile)
    photo.delete()  # the stored file is removed by a post_delete signal
    messages.success(request, "Photo deleted.")
    return redirect("edit-profile")


@login_required
@require_POST
def set_main_photo(request, photo_id):
    profile = services.get_profile(request.user)
    photo = get_object_or_404(ProfileImage, pk=photo_id, user=profile)
    lowest = profile.images.aggregate(low=Min("position"))["low"] or 0
    photo.position = lowest - 1
    photo.save(update_fields=["position"])
    messages.success(request, "Main photo updated.")
    return redirect("edit-profile")
