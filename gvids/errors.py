"""Failures as data: every error says whether anything was charged and what to do next.

Exit codes follow gflow-cli where the meaning matches (8 signed out, 9 transport: a timeout, a dropped connection or
a job still running; the error code and next_action say which, 10 refused or cooling,
11 profile locked, 13 unsafe lock path (a symlink), 16 ledger, 23 request rejected or the editor changed, 37 out of quota); gvids-only
meanings use 60+: 60 template missing, 61 sent but outcome unknown (never resend blindly), 62 file check
failed. 2 is a usage error, which includes a spend that was not confirmed.
"""
from __future__ import annotations

import time as _t
from dataclasses import dataclass, field

from .guard import redact_secrets


# What to do when an error names nothing more specific: every failure says a next step.
DEFAULT_NEXT = {
    1: "run `gvids doctor`; if it keeps happening, open an issue with `gvids doctor --bundle report.zip` attached",
    2: "check the arguments: `gvids <command> --help`",
    8: "gvids auth login",
    9: "`gvids jobs list` shows the attempt; `gvids jobs fetch <id>` picks it up later (nothing is resent)",
    10: "`gvids cooling` shows when this profile can send again",
    11: "wait for the other gvids command to finish, or close a leftover Chrome window on this profile",
    13: "remove the symlink under the data folder's locks/ and try again",
    16: "keep gvids.db (it records what was charged); run `gvids doctor` and open an issue",
    23: "Vids changed its request or page; see CONTRIBUTING.md (repair zone)",
    37: "`gvids quota` shows when the bucket resets",
    43: "`gvids cooling` shows the hold and why; the tool that set it is the one that lifts it",
    60: "reinstall gvids; a request template is missing",
    61: "never resend blindly: check `gvids quota` and `gvids jobs list`, then `gvids jobs fetch <id>` or "
        "`gvids jobs resolve <id> --void`",
    62: "check the file with ffprobe; regenerate it or fix the input",
    130: "`gvids jobs list` shows anything left unsettled; rerunning the same command will not resend it",
}


@dataclass
class GvidsError(Exception):
    code: str
    message: str
    exit_code: int = 1
    charged: str = "no"  # "no" | "yes" | "unknown"
    retryable: bool = False
    next_action: str = ""
    detail: dict = field(default_factory=dict)

    def __str__(self) -> str:  # pragma: no cover - trivial
        return f"{self.code}: {self.message}"

    def to_dict(self) -> dict:
        return {
            "ok": False,
            "error": self.code,
            "message": self.message,
            "exit_code": self.exit_code,
            "charged": self.charged,
            "retryable": self.retryable,
            "next_action": self.next_action or DEFAULT_NEXT.get(self.exit_code, DEFAULT_NEXT[1]),
            **({"detail": self.detail} if self.detail else {}),
        }


def usage(msg: str, next_action: str = "") -> GvidsError:
    return GvidsError("usage", msg, exit_code=2, next_action=next_action)


def not_signed_in(profile: str) -> GvidsError:
    cmd = "gvids auth login" + ("" if profile == "default" else f" {profile}")
    return GvidsError("auth.signed_out", f"profile {profile} is not signed in to Google", exit_code=8,
                      next_action=cmd)


def profile_locked(profile: str, holder: str) -> GvidsError:
    return GvidsError("profile.locked", f"profile {profile} is in use ({holder})", exit_code=11, retryable=True,
                      next_action="wait for the other gvids run to finish (set GVIDS_LEASE_WAIT_SECONDS to queue)")


def refused(where: str, status: int) -> GvidsError:
    """403/429: Google turned the request away (risk control or rate limit). Never charged."""
    return GvidsError("remote.refused", f"{where} refused: HTTP {status}", exit_code=10, charged="no",
                      next_action="this profile now cools down (see `gvids cooling`); do not retry at once",
                      detail={"status": status})


def _with_drift(e: GvidsError, **drift) -> GvidsError:
    """Keep what the CLI needs for drift.record(): shapes are taken from it there; it never reaches output."""
    e.drift = drift  # type: ignore[attr-defined]
    return e


def bad_request(where: str, status: int, *, request=None, reply=None) -> GvidsError:
    """Other 4xx: our request shape no longer matches what Vids accepts. Never charged."""
    return _with_drift(GvidsError("wire.rejected", f"{where} rejected the request: HTTP {status}", exit_code=23,
                                  charged="no", detail={"status": status},
                                  next_action="Vids changed a request shape: `gvids drift brief` says what to fix "
                                              "(see CONTRIBUTING.md, repair zone), or open an issue with the drift file"),
                       where=where, kind="wire", action=None, expected=request, got=reply, pair="request/reply")


def server_error(where: str, status: int) -> GvidsError:
    """5xx after the request left: it may or may not have been processed."""
    return GvidsError("submit.unknown_outcome", f"{where}: HTTP {status} from Google; outcome unknown", exit_code=61,
                      charged="unknown", detail={"status": status},
                      next_action="do NOT resend; `gvids quota` then `gvids jobs resolve <id>`")


def pending(aid: str, status: str) -> GvidsError:
    return GvidsError("input.pending", f"an earlier submit of this exact input is still {status} (attempt {aid})",
                      exit_code=61, charged="unknown", detail={"attempt": aid, "status": status},
                      next_action=f"settle it first: `gvids jobs fetch {aid}` if it has a URL, else check `gvids quota` "
                                  f"and `gvids jobs resolve {aid} --void`, adding `--abandon-paid` if it asks (--force does not skip this)")


def cooling(profile: str, until: float) -> GvidsError:
    at = _t.strftime("%H:%M", _t.localtime(until))
    return GvidsError("profile.cooling", f"profile {profile} is cooling down until {at} after Google refused a request",
                      exit_code=10, next_action=f"wait until {at}, or after looking into it, `gvids cooling --clear`",
                      detail={"profile": profile, "until": until})


def machine_held(why: str | None) -> GvidsError:
    """A machine-wide hold (none is ever set by the published gvids; a maintainer's extension may set one)."""
    return GvidsError("machine.held", f"generations and polls on this machine are held: {why or 'no reason recorded'}",
                      exit_code=43, detail={"why": why})


def internal(e: BaseException) -> GvidsError:
    # mask before cutting: a key cut in half by the slice would be too short for the mask to recognise
    return GvidsError("internal", f"{type(e).__name__}: {redact_secrets(str(e))[:300]}", exit_code=1, charged="unknown",
                      next_action="check `gvids jobs list` for an unsettled attempt before resending")


def quota_exhausted(profile: str, bucket: str, remaining: int, need: int) -> GvidsError:
    return GvidsError("quota.exhausted", f"profile {profile} has {remaining} left in {bucket}, needs {need}",
                      exit_code=37, next_action="wait for the monthly reset (`gvids quota` shows when)",
                      detail={"bucket": bucket, "remaining": remaining, "need": need})


def unknown_outcome(where: str, why: str) -> GvidsError:
    return GvidsError("submit.unknown_outcome", f"{where}: request was sent but the outcome is unknown ({why})",
                      exit_code=61, charged="unknown",
                      next_action="do NOT resend blindly; check `gvids quota` for a drop, then `gvids jobs resolve`")


def bad_media(path: str, why: str, charged: str = "yes") -> GvidsError:
    return GvidsError("media.invalid", f"{path} failed the file check: {why}", exit_code=62, charged=charged,
                      next_action="re-download with `gvids jobs fetch <id>`" if charged == "yes" else "export again")


def ui_drift(what: str, *, action: str | None = None, got=None) -> GvidsError:
    return _with_drift(GvidsError("ui.selector_drift", f"Vids editor changed: {what}", exit_code=23,
                                  detail={"action": action} if action else {},
                                  next_action="the editor's wording or layout moved: `gvids drift brief` says what to "
                                              "fix (see CONTRIBUTING.md, repair zone)"),
                       where="ui:" + (action or "editor"), kind="ui", action=action,
                       expected={"action": action, "role": "str", "name": "str"}, got=got)


def wire_shape(what: str, *, got=None) -> GvidsError:
    """A request the editor builds itself (captured, not ours) no longer has the shape gvids knows."""
    return _with_drift(GvidsError("wire.shape_changed", f"Vids request shape changed: {what}", exit_code=23,
                                  next_action="Vids changed a request the editor builds: `gvids drift brief` says what "
                                              "to fix (see CONTRIBUTING.md, repair zone)"),
                       where="wire:editor-request", kind="wire", action=None, expected=None, got=got)


def timeout(where: str, charged: str = "unknown") -> GvidsError:
    return GvidsError("transport.timeout", f"{where} timed out", exit_code=9, charged=charged, retryable=charged == "no",
                      next_action="check `gvids quota` before resending" if charged != "no" else "retry")


def network(where: str, why: str, charged: str = "unknown") -> GvidsError:
    """The connection failed under the request (reset, refused, DNS): no reply came back."""
    return GvidsError("transport.network", f"{where}: connection failed ({why})", exit_code=9, charged=charged,
                      retryable=charged == "no",
                      next_action="check `gvids quota` before resending" if charged != "no" else "retry")


def store(msg: str) -> GvidsError:
    return GvidsError("data.store", msg, exit_code=16)


def template_missing(feature: str) -> GvidsError:
    return GvidsError("wire.template_missing", f"no request template for {feature}", exit_code=60,
                      next_action="reinstall gvids; the package data is incomplete")


def spend_not_confirmed(cost: dict) -> GvidsError:
    return GvidsError("spend.unconfirmed", f"this would spend {cost}; nothing was sent", exit_code=2,
                      next_action="show the budget to the user, and rerun with --yes once they agree",
                      detail={"budget": cost})
