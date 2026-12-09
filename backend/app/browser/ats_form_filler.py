"""Fill hosted application forms on Greenhouse, Lever and Ashby.

How fields are found
--------------------
Selectors per platform go stale whenever an ATS ships a redesign, so fields
are matched by *meaning*: for each visible input the page reports its label
text (``<label for>``, wrapping label, ``aria-label``, ``aria-labelledby``,
placeholder, ``name``, ``id``), and :func:`classify_field` maps that text to a
profile key with ordered regex rules. Known platform field names (e.g.
Greenhouse ``first_name``, Lever ``urls[LinkedIn]``, Ashby
``_systemfield_email``) are included in that text, so they still match
directly.

Safety
------
* Only data the user stored in their profile is entered. Custom questions the
  filler cannot answer from the profile are reported back, never invented.
* A visible CAPTCHA stops the run with ``NEEDS_ACTION``; it is never solved or
  bypassed.
* ``submit=False`` (the default) fills, screenshots and stops. The submit
  button is only clicked when the caller passes ``submit=True``, which the
  executor does only for a human-approved application with
  ``AUTO_SUBMIT_ENABLED`` on and ``DRY_RUN`` off.
"""
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Dict, List, Optional
from urllib.parse import urlparse

from app.core.config import settings
from app.core.logging_config import logger


def detect_platform(url: str) -> Optional[str]:
    host = (urlparse(url or "").hostname or "").lower()
    path = (urlparse(url or "").path or "").lower()
    if host.endswith("greenhouse.io"):
        return "greenhouse"
    if host.endswith("lever.co"):
        return "lever"
    if host.endswith("ashbyhq.com"):
        return "ashby"
    if "gh_jid=" in (url or ""):
        return "greenhouse"
    return None


def application_form_url(url: str) -> str:
    """URL of the page that contains the form itself."""
    platform = detect_platform(url)
    if platform == "greenhouse":
        # Companies often redirect their board to a custom careers site (where
        # a newsletter form must never be mistaken for the application). The
        # embed endpoint always serves the plain Greenhouse form.
        m = re.search(r"greenhouse\.io/([\w-]+)/jobs/(\d+)", url)
        if m:
            return f"https://job-boards.greenhouse.io/embed/job_app?for={m.group(1)}&token={m.group(2)}"
        return url
    if platform == "lever" and not url.rstrip("/").endswith("/apply"):
        return url.rstrip("/") + "/apply"
    if platform == "ashby" and not url.rstrip("/").endswith("/application"):
        return url.rstrip("/") + "/application"
    return url


@dataclass
class ApplicantData:
    first_name: str = ""
    last_name: str = ""
    email: str = ""
    phone: str = ""
    location: str = ""
    current_company: str = ""
    current_title: str = ""
    linkedin: str = ""
    github: str = ""
    portfolio: str = ""
    resume_path: str = ""
    cover_letter_text: str = ""

    @property
    def full_name(self) -> str:
        return f"{self.first_name} {self.last_name}".strip()

    @classmethod
    def from_profile(cls, profile, email: str, resume_path: str = "", cover_letter: str = "") -> "ApplicantData":
        name = (getattr(profile, "full_name", "") or "").strip()
        first, _, last = name.partition(" ")
        location = ", ".join(p for p in (getattr(profile, "city", ""), getattr(profile, "country", "")) if p)
        return cls(
            first_name=first,
            last_name=last.strip(),
            email=email or "",
            phone=getattr(profile, "phone", "") or "",
            location=location,
            current_title=getattr(profile, "current_title", "") or "",
            linkedin=getattr(profile, "linkedin_url", "") or "",
            github=getattr(profile, "github_url", "") or "",
            portfolio=getattr(profile, "portfolio_url", "") or "",
            resume_path=resume_path or "",
            cover_letter_text=cover_letter or "",
        )

    def value_for(self, key: str) -> str:
        if key == "full_name":
            return self.full_name
        return getattr(self, key, "") or ""


# Ordered: the first matching rule wins, so more specific rules come first.
_FIELD_RULES = [
    ("resume", r"\b(resume|résumé|cv)\b"),
    ("cover_letter_text", r"cover[\s_-]*letter"),
    ("first_name", r"first[\s_-]*name|given[\s_-]*name|\bfname\b|preferred first"),
    ("last_name", r"last[\s_-]*name|surname|family[\s_-]*name|\blname\b"),
    ("email", r"e-?mail"),
    ("phone", r"phone|mobile|tel\b|telephone"),
    ("linkedin", r"linked\s*in"),
    ("github", r"git\s*hub"),
    ("portfolio", r"portfolio|personal (web)?site|website|\burls?\[other\]|blog"),
    ("current_title", r"(current|previous|most recent)[^?|]{0,25}(job )?title"),
    ("current_company", r"(current|previous|most recent)[^?|]{0,25}(company|employer)|\borg\b|organi[sz]ation"),
    ("location", r"location|city|where are you (based|located)"),
    # Only a label that *starts* with "name": "Name of your university" or
    # "Hiring manager name" must not receive the applicant's name.
    ("full_name", r"full[\s_-]*name|_systemfield_name|^\s*(your\s+)?name\b(?!\s+of)"),
]
_COMPILED_RULES = [(k, re.compile(p, re.IGNORECASE)) for k, p in _FIELD_RULES]

# Never auto-fill these even if their label mentions a profile word
# (e.g. "Have you worked at <company> before? If yes, what was your email?").
_SKIP_RE = re.compile(
    r"sponsor|visa|authori[sz]|salary|compensation|gender|race|ethnic|veteran|disabilit|"
    r"hispanic|pronoun|referr|how did you hear|consent|agree|acknowledg|previously (worked|applied)",
    re.IGNORECASE,
)


def classify_field(descriptor: str, input_type: str = "") -> Optional[str]:
    """Map a field's label/name text to an :class:`ApplicantData` key."""
    text = (descriptor or "").strip()
    itype = (input_type or "").lower()
    if itype == "file":
        if re.search(r"cover[\s_-]*letter", text, re.IGNORECASE):
            return None  # we only upload the resume file
        return "resume"
    if not text or _SKIP_RE.search(text):
        return None
    if itype == "email":
        return "email"
    if itype == "tel":
        return "phone"
    for key, rx in _COMPILED_RULES:
        if rx.search(text):
            if key == "resume":
                # A text box labelled "resume" is a paste-resume area; skip.
                return None
            return key
    return None


_CAPTCHA_SELECTORS = [
    'iframe[src*="recaptcha"][src*="bframe"]',
    'iframe[src*="hcaptcha.com"][src*="challenge"]',
    'iframe[title*="challenge" i]',
    "#cf-challenge-running",
    'iframe[src*="challenges.cloudflare.com"]',
]

_SUBMIT_SELECTORS = [
    'button[type="submit"]:has-text("Submit")',
    'button:has-text("Submit application")',
    'button:has-text("Submit Application")',
    'input[type="submit"]',
    'button[type="submit"]',
]

_CONFIRMATION_RE = re.compile(
    r"thank(s| you)[^.]{0,40}(appl|interest)|application (has been |was )?(received|submitted)|"
    r"we('ve| have) received your application",
    re.IGNORECASE,
)

# Enumerate fillable fields with their human-readable label text. Each field is
# tagged with data-jobagent-id so Playwright can address it without relying on
# the ATS's own (unstable) ids and class names.
_ENUMERATE_JS = r"""
() => {
  const out = [];
  const els = Array.from(document.querySelectorAll('input, textarea'));
  let n = 0;
  for (const el of els) {
    const type = (el.getAttribute('type') || el.tagName).toLowerCase();
    if (['hidden','submit','button','checkbox','radio','image','reset'].includes(type)) continue;
    const style = window.getComputedStyle(el);
    const hiddenFile = type === 'file';
    if (!hiddenFile && (style.display === 'none' || style.visibility === 'hidden' || el.offsetParent === null)) continue;
    const parts = [];
    if (el.id) {
      const l = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
      if (l) parts.push(l.innerText);
    }
    const wrap = el.closest('label'); if (wrap) parts.push(wrap.innerText);
    const lb = el.getAttribute('aria-labelledby');
    if (lb) lb.split(/\s+/).forEach(id => { const x = document.getElementById(id); if (x) parts.push(x.innerText); });
    // Ashby / Lever put the label in a sibling or ancestor container.
    const box = el.closest('.application-question') || el.closest('li') ||
                el.closest('[class*="question" i]') || el.closest('[class*="field" i]');
    if (box && parts.length === 0) {
      const l2 = box.querySelector('.application-label, label, legend, .text');
      if (l2) parts.push(l2.innerText.split('\n')[0]);
    }
    ['aria-label','placeholder','name','id','autocomplete'].forEach(a => { const v = el.getAttribute(a); if (v) parts.push(v); });
    const id = 'ja-' + (n++);
    el.setAttribute('data-jobagent-id', id);
    out.push({
      id, type, label: parts.join(' | ').replace(/\s+/g, ' ').slice(0, 300),
      required: el.required || el.getAttribute('aria-required') === 'true' || /\*/.test(parts[0] || ''),
      value: el.value || '',
      combobox: el.getAttribute('role') === 'combobox' || !!el.getAttribute('aria-autocomplete'),
    });
  }
  return out;
}
"""


@dataclass
class FillResult:
    platform: str
    url: str
    filled: Dict[str, str] = field(default_factory=dict)  # key -> field label
    resume_uploaded: bool = False
    unfilled_required: List[str] = field(default_factory=list)
    captcha_detected: bool = False
    submitted: bool = False
    confirmed: bool = False
    screenshot_path: str = ""
    error: str = ""

    @property
    def ready_to_submit(self) -> bool:
        return not self.error and not self.captcha_detected and not self.unfilled_required

    def summary(self) -> str:
        bits = [f"{self.platform}: filled {len(self.filled)} fields"]
        bits.append("resume uploaded" if self.resume_uploaded else "no resume uploaded")
        if self.unfilled_required:
            bits.append(f"{len(self.unfilled_required)} required question(s) need you: "
                        + "; ".join(q[:80] for q in self.unfilled_required[:5]))
        if self.captcha_detected:
            bits.append("CAPTCHA shown: finish in the browser")
        if self.submitted:
            bits.append("submitted" + (" and confirmed" if self.confirmed else ", confirmation not detected"))
        if self.error:
            bits.append(f"error: {self.error}")
        return "; ".join(bits)


class ATSFormFiller:
    def __init__(self, timeout_seconds: Optional[int] = None):
        self.timeout_ms = int((timeout_seconds or settings.FORM_FILL_TIMEOUT_SECONDS) * 1000)

    async def fill(self, page, url: str, data: ApplicantData, submit: bool = False,
                   screenshot_name: str = "application") -> FillResult:
        platform = detect_platform(url) or "generic"
        form_url = application_form_url(url)
        result = FillResult(platform=platform, url=form_url)
        try:
            await page.goto(form_url, wait_until="domcontentloaded", timeout=self.timeout_ms)
            try:
                await page.wait_for_selector("input, textarea", timeout=min(self.timeout_ms, 20000))
            except Exception:
                result.error = "No application form found on the page"
                return result

            if platform != "generic" and detect_platform(page.url) != platform:
                result.error = (f"Redirected off {platform} to {urlparse(page.url).hostname}; "
                                "this company uses its own careers site, apply there manually")
                return result

            # Pass 1: upload the resume first. Greenhouse and Ashby parse an
            # uploaded resume and overwrite the text fields with what they
            # extracted, which wiped values typed before the upload.
            fields = await page.evaluate(_ENUMERATE_JS)
            resume_field_labels = []
            for f in fields:
                if classify_field(f["label"], f["type"]) != "resume":
                    continue
                resume_field_labels.append(f)
                if result.resume_uploaded or not data.resume_path or not os.path.isfile(data.resume_path):
                    continue
                try:
                    await page.locator(f'[data-jobagent-id="{f["id"]}"]').set_input_files(
                        data.resume_path, timeout=10000)
                    result.resume_uploaded = True
                except Exception as e:
                    logger.warning(f"Resume upload failed on {platform}: {e}")
            if result.resume_uploaded:
                try:
                    await page.wait_for_load_state("networkidle", timeout=8000)
                except Exception:
                    pass
                await page.wait_for_timeout(1500)
            elif any(f["required"] for f in resume_field_labels):
                result.unfilled_required.append("Resume/CV upload")

            # Pass 2: text fields, re-enumerated because parsing may re-render.
            fields = await page.evaluate(_ENUMERATE_JS)
            used_keys = set()
            for f in fields:
                key = classify_field(f["label"], f["type"])
                if key == "resume" or f["type"] == "file":
                    continue
                locator = page.locator(f'[data-jobagent-id="{f["id"]}"]')
                value = data.value_for(key) if key else ""
                # Don't put the same value into two different boxes (e.g. a
                # second location question). Our profile value replaces
                # whatever the ATS's resume parser guessed.
                if key and value and key not in used_keys:
                    try:
                        await locator.fill(value, timeout=5000)
                        if f.get("combobox"):
                            # Autocomplete (e.g. Greenhouse location): click the first
                            # suggestion. Never press Enter here: inside a <form> it can
                            # trigger submission.
                            await self._pick_first_option(page)
                        result.filled[key] = f["label"][:120]
                        used_keys.add(key)
                        continue
                    except Exception as e:
                        logger.debug(f"Could not fill {key} ({f['label'][:60]}): {e}")
                if f["required"] and not f["value"] and f["label"].strip():
                    result.unfilled_required.append(f["label"][:200])

            # Required selects/radios/checkboxes are custom questions too.
            result.unfilled_required.extend(await self._unanswered_required_choices(page))
            result.unfilled_required = self._dedupe_questions(result.unfilled_required, result.filled)

            result.captcha_detected = await self._captcha_visible(page)
            result.screenshot_path = await self._screenshot(page, screenshot_name)

            if submit:
                if not result.ready_to_submit:
                    logger.info(f"Not submitting {form_url}: {result.summary()}")
                    return result
                clicked = await self._click_if_visible(page, _SUBMIT_SELECTORS)
                if not clicked:
                    result.error = "Submit button not found"
                    return result
                result.submitted = True
                result.confirmed = await self._wait_for_confirmation(page)
                result.captcha_detected = result.captcha_detected or await self._captcha_visible(page)
                result.screenshot_path = await self._screenshot(page, screenshot_name + "_after_submit")
        except Exception as e:
            result.error = f"{type(e).__name__}: {e}"[:300]
            logger.error(f"Form fill failed for {form_url}: {result.error}")
            try:
                result.screenshot_path = await self._screenshot(page, screenshot_name + "_error")
            except Exception:
                pass
        return result

    async def _pick_first_option(self, page) -> bool:
        try:
            opt = page.locator('[role="option"]:visible').first
            await opt.wait_for(state="visible", timeout=4000)
            await opt.click(timeout=3000)
            return True
        except Exception:
            return False

    @staticmethod
    def _dedupe_questions(questions: List[str], filled: Dict[str, str]) -> List[str]:
        """Comboboxes report twice (visible box + hidden validator input); keep
        one readable label per question and drop ones we already filled."""
        def head(q: str) -> str:
            return q.split(" | ")[0].strip()

        done = {head(v).lower() for v in filled.values()}
        seen, out = set(), []
        for q in questions:
            h = head(q)
            if h and h.lower() not in seen and h.lower() not in done:
                seen.add(h.lower())
                out.append(h)
        return out

    async def _unanswered_required_choices(self, page) -> List[str]:
        try:
            return await page.evaluate(r"""
            () => {
              const out = [];
              document.querySelectorAll('select[required], select[aria-required="true"]').forEach(s => {
                if (!s.value) { const l = s.id && document.querySelector(`label[for="${CSS.escape(s.id)}"]`);
                  out.push(((l && l.innerText) || s.name || 'Required dropdown').slice(0, 200)); }
              });
              const groups = {};
              document.querySelectorAll('input[type=radio][required], input[type=checkbox][required]').forEach(i => {
                const k = i.name || i.id;
                if (!(k in groups)) {
                  const box = i.closest('fieldset, li, .application-question, [class*="question" i]');
                  const lab = box && (box.querySelector('legend, label, .text, .application-label') || box);
                  groups[k] = { checked: false, label: ((lab && lab.innerText) || k).split('\n')[0].slice(0, 200) };
                }
                groups[k].checked = groups[k].checked || i.checked;
              });
              Object.values(groups).forEach(g => { if (!g.checked) out.push(g.label); });
              return out;
            }""")
        except Exception:
            return []

    async def _captcha_visible(self, page) -> bool:
        for sel in _CAPTCHA_SELECTORS:
            try:
                loc = page.locator(sel)
                if await loc.count() and await loc.first.is_visible():
                    return True
            except Exception:
                continue
        return False

    async def _click_if_visible(self, page, selectors: List[str]) -> bool:
        for sel in selectors:
            try:
                loc = page.locator(sel)
                if await loc.count() and await loc.first.is_visible():
                    await loc.first.click(timeout=5000)
                    return True
            except Exception:
                continue
        return False

    async def _wait_for_confirmation(self, page, seconds: int = 15) -> bool:
        for _ in range(seconds * 2):
            try:
                text = await page.inner_text("body", timeout=2000)
                if _CONFIRMATION_RE.search(text or ""):
                    return True
                if re.search(r"/(thanks|thank-you|confirmation|submitted)", page.url, re.IGNORECASE):
                    return True
            except Exception:
                pass
            await page.wait_for_timeout(500)
        return False

    async def _screenshot(self, page, name: str) -> str:
        os.makedirs(settings.SCREENSHOTS_DIR, exist_ok=True)
        ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", name)[:80]
        path = os.path.join(settings.SCREENSHOTS_DIR, f"{safe}_{ts}.png")
        await page.screenshot(path=path, full_page=True)
        return path


ats_form_filler = ATSFormFiller()
