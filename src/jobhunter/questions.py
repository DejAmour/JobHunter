"""Answer a form's questions, deterministically, from the answer bank.

Two kinds of question appear on an application form, and they deserve different
treatment:

* **Facts.** "Do you require sponsorship?" on a UK role is not a judgement call.
  It is a value in the answer bank, and answering it is just transcription.
* **Words.** "Why this role?" is writing. It is answered from a library of
  paragraphs you wrote, with the company and role substituted in — not generated
  afresh, because a fresh paragraph is one you have not read.

Everything else — salary expectations with nothing in the bank, a field asking
for a profile that does not exist, anything about gender, ethnicity, veteran
status, disability, religion or criminal history — is left alone and reported.
A blank field that the employer's own validation rejects is a much better outcome
than a confident invention.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# Never answered, whatever the bank says. These are declarations about a person,
# not data entry, and getting one wrong is worse than leaving the form empty.
PROTECTED = re.compile(
    r"\b(gender|sex\b|ethnic\w*|race\b|racial|veteran|disabilit\w*|religio\w*|"
    r"sexual orientation|date of birth|\bage\b|criminal|conviction|"
    r"background check|drug|marital|nationality)\b",
    re.I,
)

# Which voluntary-disclosure answer a protected question would use, if the
# candidate stored one. Nothing is stored by default.
DISCLOSURE_KEYS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"gender|sex\b", re.I), "gender"),
    (re.compile(r"ethnic|race\b|racial", re.I), "ethnicity"),
    (re.compile(r"veteran", re.I), "veteran_status"),
    (re.compile(r"disabilit", re.I), "disability"),
)


@dataclass
class Context:
    """What an answer may depend on."""

    market: str = "uk"
    company: str = ""
    role: str = ""
    answers: dict = field(default_factory=dict)
    profile: dict = field(default_factory=dict)
    candidate: dict = field(default_factory=dict)
    evidence: list[str] = field(default_factory=list)
    disclosures: dict = field(default_factory=dict)

    def get(self, key: str, default: str = "") -> str:
        return str(self.answers.get(key, default) or default)

    def get_disclosure(self, key: str) -> str:
        """A voluntary-disclosure answer, only if the candidate stored one."""
        return str(self.disclosures.get(key, "") or "")


@dataclass(frozen=True)
class Answer:
    value: str
    confidence: str  # "certain" (a fact from the bank) or "review" (needs a human)
    reason: str


def question_text(element) -> str:
    """The words a person would read as the question.

    For a radio group the question is the fieldset legend; the radio's own label
    is the option ("Yes", "No"), which would be useless as a lookup key. Workable
    uses no legend: its fieldset points at the question with ``aria-labelledby``,
    which is the same statement in a different attribute.
    """
    return element.evaluate(
        """
        (el) => {
          const clean = (t) => (t || '').replace(/\\s+/g, ' ').trim();
          const byIds = (ids) => clean(String(ids || '').split(/\\s+/).map((id) => {
            const node = id ? document.getElementById(id) : null;
            return node ? node.innerText : '';
          }).join(' '));
          const type = (el.type || '').toLowerCase();
          const fieldset = el.closest('fieldset');
          if ((type === 'radio' || type === 'checkbox') && fieldset) {
            const legend = fieldset.querySelector('legend');
            if (legend && clean(legend.innerText)) return clean(legend.innerText);
            const labelled = byIds(fieldset.getAttribute('aria-labelledby'));
            if (labelled) return labelled;
          }
          // A radio's own label is its option ("Completed"), so the question
          // comes from the field entry around the group when there is one.
          if (type === 'radio' || type === 'checkbox') {
            const entry = el.closest('[data-field-path]');
            if (entry) {
              const own = entry.querySelector('label');
              if (own && clean(own.innerText)) return clean(own.innerText);
            }
          }
          if (el.labels && el.labels.length) return clean(el.labels[0].innerText);
          if (fieldset) {
            const legend = fieldset.querySelector('legend');
            if (legend) return clean(legend.innerText);
            const labelled = byIds(fieldset.getAttribute('aria-labelledby'));
            if (labelled) return labelled;
          }
          // Ashby's date inputs carry no id, so the label's `for` points at
          // nothing; the field entry around them still holds the question.
          const entry = el.closest('[data-field-path]');
          if (entry) {
            const own = entry.querySelector('label');
            if (own && clean(own.innerText)) return clean(own.innerText);
          }
          const aria = el.getAttribute('aria-label') || el.getAttribute('placeholder');
          if (aria) return clean(aria);
          return clean(el.getAttribute('name') || el.id || '');
        }
        """
    )


def widget_of(element) -> str:
    return element.evaluate(
        """
        (el) => {
          const tag = el.tagName.toLowerCase();
          if (tag === 'select') return 'select';
          if (tag === 'textarea') return 'text';
          if (tag === 'input') return (el.type || 'text').toLowerCase();
          return 'text';
        }
        """
    )


# --- fact rules ----------------------------------------------------------

YES = Answer("Yes", "certain", "answer bank: right to work held, no sponsorship needed")
NO = Answer("No", "certain", "answer bank: no sponsorship needed")

# Places a question can name. A form that asks about work authorisation in the
# United States is not asking about the market this candidate can work in, and
# answering "Yes" because the answer bank says "no sponsorship needed" would be a
# false statement on a legal declaration.
COUNTRIES: dict[str, tuple[str, ...]] = {
    "uk": ("united kingdom", "great britain", "britain", "england", "scotland", "wales", "northern ireland", "uk"),
    "au": ("australia",),
    "us": ("united states", "usa", "u.s.", "u.s.a.", "america"),
    "ca": ("canada",),
    "ie": ("ireland",),
    "de": ("germany",),
    "fr": ("france",),
    "nl": ("netherlands",),
    "sg": ("singapore",),
    "hk": ("hong kong",),
    "in": ("india",),
    "ae": ("united arab emirates", "dubai", "abu dhabi"),
}


# Bare "US" is ambiguous — "why do you want to work for us" is not a country — so
# it is matched by context rather than as a word.
US_CONTEXT = re.compile(
    r"\b(?:in|the|to|for|across|within)\s+(?:the\s+)?us\b|\bu\.s\.|\bus[ -]based\b|\bus\s+work\b",
    re.I,
)


def country_in(text: str) -> str:
    """Which country a question names, or '' when it names none.

    Punctuation is normalised to spaces first: a question ends with "?", so the
    naive " United States " test missed "United States?".
    """
    lowered = re.sub(r"[^a-z0-9.']+", " ", text.lower()).strip()
    padded = f" {lowered} "
    for code, words in COUNTRIES.items():
        for word in words:
            if f" {word} " in padded:
                return code
    if US_CONTEXT.search(text):
        return "us"
    return ""


def _rule_sponsorship(label: str, ctx: Context) -> Answer:
    if ctx.candidate.get("needs_sponsorship"):
        return Answer("Yes", "review", "config says this candidate needs sponsorship")
    named = country_in(label)
    if named and named != ctx.market:
        return Answer(
            "",
            "review",
            f"question names {named.upper()}; you are not entitled to work there, so this is your call",
        )
    return NO


def _rule_authorised(label: str, ctx: Context) -> Answer:
    if ctx.candidate.get("needs_sponsorship"):
        return Answer("No", "review", "config says this candidate needs sponsorship")
    named = country_in(label)
    if named and named != ctx.market:
        return Answer(
            "",
            "review",
            f"question names {named.upper()}; you are not authorised to work there",
        )
    return YES


def _rule_salary(label: str, ctx: Context) -> Answer:
    # An internship pays a stipend, and a salary expectation on a summer
    # placement reads as someone who misread the advert. Leave it for a human.
    if re.search(r"\bintern(ship)?s?\b|\bplacement\b|\bsummer\b|work experience", ctx.role or "", re.I):
        return Answer("", "review", "internship or placement: no salary expectation stated")
    value = ctx.get("salary_expectation")
    if not value:
        return Answer("", "review", "no salary expectation in the answer bank")
    return Answer(value, "review", "answer bank: salary_expectation; check it suits this role")


def _rule_start_date(label: str, ctx: Context) -> Answer:
    """A start date is a date, not a notice period.

    "4 weeks from today" is the standing answer; it is computed here rather
    than stored so it cannot go stale. A bank value wins if one is set.
    """
    from datetime import date, timedelta

    explicit = ctx.get("start_date")
    if explicit:
        return Answer(explicit, "certain", "answer bank: start_date")
    when = date.today() + timedelta(weeks=4)
    return Answer(when.isoformat(), "certain", f"4 weeks from today ({when.isoformat()})")


# Questions whose own wording trips the protected list, answered before it runs.
# The Disability Confident scheme names disability in the question itself; the
# decision being asked for is whether to join it, and the candidate has stated
# that explicitly. Nothing here is inferred from a disclosure.
EARLY_RULES: tuple[tuple[re.Pattern[str], object], ...] = (
    (
        re.compile(
            r"disability confident|guaranteed (?:participation|interview)|"
            r"opt in.{0,80}scheme|would you like to .?opt in",
            re.I,
        ),
        lambda label, ctx: _from_bank(ctx, "disability_confident_opt_in", "no answer for the scheme"),
    ),
    (
        # The dependent question's option text reads "Yes, please select your
        # current right to work / visa status" — which contains the phrase but is
        # really a yes/no. Those fall through to the authorised-to-work rule.
        re.compile(r"current right to work|right to work\s*/\s*visa|visa status", re.I),
        lambda label, ctx: (
            _from_bank(ctx, "right_to_work_status", "no answer for visa status")
            if not label.strip().lower().startswith("yes")
            else None
        ),
    ),
)

RULES: tuple[tuple[re.Pattern[str], object], ...] = (
    # --- the questions that decide an application ------------------------
    # Ordered before the generic sponsorship rule, because M&G's visa question
    # reads "M&G does not offer Skilled Worker visa sponsorship ... Do you meet
    # this requirement?" and the generic rule would answer "No" to a question
    # whose answer is "Yes".
    (
        re.compile(r"skilled worker visa|meet this requirement|right to work.{0,40}sponsor", re.I),
        lambda label, ctx: _from_bank(ctx, "sponsorship_requirement", "no answer for the visa requirement"),
    ),
    (
        re.compile(r"september 2027|able to join us|join us during|commencing during", re.I),
        lambda label, ctx: _from_bank(ctx, "can_start_2027", "no answer for the 2027 start date"),
    ),
    (
        re.compile(r"commit to working in person|in person from the required location|relocation expenses", re.I),
        lambda label, ctx: _from_bank(ctx, "in_person_commitment", "no answer for the in-person commitment"),
    ),
    (
        re.compile(r"more than one application|one graduate or one internship", re.I),
        lambda label, ctx: _from_bank(ctx, "multiple_applications_2027", "no answer for multiple applications"),
    ),
    (
        re.compile(r"public official|corporate customer|vendor or supplier|conflicts? of interest", re.I),
        lambda label, ctx: _from_bank(ctx, "conflicts_of_interest", "no answer for conflicts of interest"),
    ),
    (
        re.compile(r"reasonable adjustment", re.I),
        lambda label, ctx: _from_bank(ctx, "reasonable_adjustments", "no answer for adjustments"),
    ),
    (
        re.compile(r"\bopt in\b|online assessment|assessment process", re.I),
        lambda label, ctx: _from_bank(ctx, "assessment_opt_in", "no answer for the assessment opt-in"),
    ),
    (
        re.compile(r"\bpwc\b|auditor", re.I),
        lambda label, ctx: _from_bank(ctx, "worked_for_pwc", "no answer for the auditor question"),
    ),
    (
        re.compile(r"require (?:a |any )?visa|need (?:a |any )?visa|visa to work", re.I),
        _rule_sponsorship,
    ),
    (
        re.compile(r"(require|need).{0,30}sponsor|sponsorship", re.I),
        _rule_sponsorship,
    ),
    (
        re.compile(r"authori[sz]ed to work|right to work|legally (?:able|entitled|permitted) to work", re.I),
        _rule_authorised,
    ),
    (
        re.compile(
            r"start date|date.{0,40}start|available to start|when.{0,30}(?:start|join|commence)"
            r"|earliest.{0,20}(?:start|join|availability)",
            re.I,
        ),
        _rule_start_date,
    ),
    (
        re.compile(r"notice period|when can you start|available to start|earliest start", re.I),
        lambda label, ctx: _from_bank(ctx, "notice_period"),
    ),
    (
        re.compile(r"salary|compensation expectation|remuneration|day rate", re.I),
        _rule_salary,
    ),
    (
        re.compile(r"relocat", re.I),
        lambda label, ctx: _from_bank(ctx, "willing_to_relocate"),
    ),
    (
        re.compile(r"how did you (?:hear|find)|where did you (?:hear|see)|source of application", re.I),
        lambda label, ctx: _from_bank(ctx, "how_did_you_hear", "no source recorded"),
    ),
    (
        # "Title" alone is a job title far more often than a salutation, so the
        # prefix rule is anchored rather than loose.
        re.compile(r"\bprefix\b|\bsalutation\b|^\s*title\s*$", re.I),
        lambda label, ctx: _from_bank(ctx, "prefix", "no prefix or salutation recorded"),
    ),
    (
        re.compile(r"phone (?:device )?type|device type", re.I),
        lambda label, ctx: _from_bank(ctx, "phone_device_type", "no phone device type recorded"),
    ),
    (
        re.compile(
            r"previous\s*worker|former\s*worker|previously\s+worked|"
            r"previously\s+(?:been\s+)?employed|employed by (?:us|this|the company)|"
            r"worked (?:for|at|with) (?:us|this|the company)|"
            r"ever\s+worked\s+(?:for|at|with)|(?:currently\s+work|worked)\s*,\s*or\s+have\s+you\s+ever|"
            r"current or former employee",
            re.I,
        ),
        lambda label, ctx: _from_bank(ctx, "previous_worker", "no answer for former employment"),
    ),
    (
        re.compile(r"linkedin|profile url|website|portfolio|github", re.I),
        lambda label, ctx: _from_bank(ctx, "linkedin", "no profile URL in the answer bank"),
    ),
    (
        re.compile(r"current (?:employer|company)|present employer", re.I),
        lambda label, ctx: _from_bank(ctx, "current_employer", "no current employer recorded"),
    ),
    (
        re.compile(r"current (?:job )?title|present position|job title", re.I),
        lambda label, ctx: _from_bank(ctx, "current_title", "no current title recorded"),
    ),
    (
        re.compile(r"\b2[.:]1\b|first[- ]class|degree classification|degree result", re.I),
        lambda label, ctx: Answer(
            "Yes" if "distinction" in ctx.get("education_result").lower() else "",
            "review",
            "MSc Mathematical Finance, Distinction (2026) - confirm this satisfies the 2:1 requirement",
        ),
    ),
    (
        re.compile(r"universit|which (?:school|college)|institution", re.I),
        lambda label, ctx: _from_bank(ctx, "education_school"),
    ),
    (
        re.compile(r"subject area|field of study|what (?:did|do) you study|discipline", re.I),
        lambda label, ctx: _from_bank(ctx, "education_field"),
    ),
    (
        # "Degree status" asks whether it is finished, not what it is, and the
        # qualification string is not one of its options.
        re.compile(r"highest (?:level of )?education|highest qualification|degree(?!\s*(?:status|class|grade))", re.I),
        lambda label, ctx: _from_bank(ctx, "highest_qualification"),
    ),
    (
        re.compile(r"professional qualification|certification|chartered", re.I),
        lambda label, ctx: _from_bank(ctx, "professional_qualifications"),
    ),
    (
        re.compile(r"years of experience|how many years", re.I),
        lambda label, ctx: _years(label, ctx),
    ),
)

FREE_TEXT = re.compile(
    r"why (?:do you want|are you interested|this role|us\b|our company|join)|"
    r"cover letter|anything else|additional information|tell us about|"
    r"what (?:attracts|interests) you|motivat",
    re.I,
)

# Which library paragraph a free-text question wants. Order matters: "why do you
# want to work for us" is about the firm, and would otherwise match the role rule
# first.
FREE_TEXT_KEYS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"why (?:do you want to )?(?:work (?:for|with) )?(?:us|our (?:company|firm|organisation|organization))|"
            r"what do you know about|what attracts you to (?:us|the firm)",
            re.I,
        ),
        "why_company",
    ),
    (
        re.compile(
            r"why (?:do you want|are you interested in?|this role|apply)|what attracts|motivat",
            re.I,
        ),
        "why_role",
    ),
    (re.compile(r"strength|what makes you|why should we", re.I), "strengths"),
    (re.compile(r"career|five years|goals|aspiration", re.I), "career_goals"),
    (re.compile(r"anything else|additional|gap|anything we should know", re.I), "additional"),
)


def _from_bank(ctx: Context, key: str, missing_reason: str = "") -> Answer:
    value = ctx.get(key)
    if not value:
        return Answer("", "review", missing_reason or f"no answer for {key} in the bank")
    return Answer(value, "certain", f"answer bank: {key}")


def _years(label: str, ctx: Context) -> Answer:
    # "Do you have 1-6 years of experience in private equity?" is a yes/no
    # question, and "3" is not one of its answers.
    if re.search(r"^\s*(?:do|does|did|have|has|are|is|can|will|would)\b", label, re.I):
        return Answer("", "review", "yes/no question: your own answer, not a number")
    years = ctx.candidate.get("years_experience")
    if years is None:
        return Answer("", "review", "no years_experience in config")
    return Answer(str(int(years)) if float(years).is_integer() else str(years), "certain", "config: years_experience")


def answer_for(label: str, ctx: Context) -> Answer | None:
    """An answer for a question, or None when nothing sensible can be said."""
    text = " ".join((label or "").split())
    if not text:
        return None
    for pattern, rule in EARLY_RULES:
        if pattern.search(text):
            answer = rule(text, ctx)
            if answer is not None:
                return answer
    if PROTECTED.search(text):
        for pattern, key in DISCLOSURE_KEYS:
            if pattern.search(text):
                stored = ctx.get_disclosure(key)
                if stored:
                    return Answer(stored, "review", f"your stored {key} answer; check it before submitting")
        return Answer("", "review", "protected question: yours to answer, never guessed")

    for pattern, rule in RULES:
        if pattern.search(text):
            return rule(text, ctx)

    if FREE_TEXT.search(text):
        return _library_answer(text, ctx)
    return None


def _library_answer(label: str, ctx: Context) -> Answer:
    library = ctx.answers.get("free_text")
    if not isinstance(library, dict):
        return Answer("", "review", "free-text question: no answer library in config")

    for pattern, key in FREE_TEXT_KEYS:
        if pattern.search(label):
            template = str(library.get(key, "") or "")
            if not template:
                return Answer("", "review", f"free-text question: no '{key}' paragraph written yet")
            return Answer(render(template, ctx), "review", f"your '{key}' paragraph; read it before submitting")

    return Answer("", "review", "free-text question: no matching paragraph in the library")


def render(template: str, ctx: Context) -> str:
    """Substitute the few placeholders the library may use.

    Deliberately a fixed vocabulary rather than a template language: an answer
    that can execute logic is an answer you cannot review at a glance.
    """
    evidence = " ".join(ctx.evidence[:2]) if ctx.evidence else ""
    return (
        template.replace("{company}", ctx.company)
        .replace("{role}", ctx.role)
        .replace("{market}", "the UK" if ctx.market == "uk" else "Australia")
        .replace("{evidence}", evidence)
        .strip()
    )
