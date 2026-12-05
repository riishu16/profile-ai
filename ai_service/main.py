import os
import re
import json
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv
from groq import Groq
from pydantic import BaseModel
from pypdf import PdfReader
from docx import Document
from fastapi import FastAPI, UploadFile, File, Form
from fastapi.middleware.cors import CORSMiddleware

# ---------------------------------------------------------------
# Setup
# ---------------------------------------------------------------
load_dotenv()
my_api_key = os.getenv("GROQ_API_KEY")

if not my_api_key:
    raise ValueError("API key kaha hai bhai")

client = Groq(api_key=my_api_key)
model = "openai/gpt-oss-120b"


# ---------------------------------------------------------------
# Models (schemas)
# ---------------------------------------------------------------
class JobD(BaseModel):
    role: str
    required_skills: list[str]
    preferred_skills: list[str]
    minimum_experience: float | None
    education_requirements: list[str]
    responsibilities: list[str]


class Experience(BaseModel):
    company: str | None = None
    role: str | None = None
    duration: str | None = None
    description: str | None = None
    skills_used: list[str] = []


class Resume(BaseModel):
    name: str | None = None
    email: str | None = None
    phone: str | None = None

    total_experience_years: float | None = None

    skills: list[str] = []
    experiences: list[Experience] = []
    education: list[str] = []
    projects: list[str] = []
    certifications: list[str] = []


class MatchResult(BaseModel):
    score: float
    matching_skills: list[str]
    missing_skills: list[str]
    experience_met: bool
    verdict: str


jobd_schema = JobD.model_json_schema()
resume_schema = Resume.model_json_schema()
match_schema = MatchResult.model_json_schema()


# ---------------------------------------------------------------
# Helper: LLM call that returns JSON
# ---------------------------------------------------------------
def ask_llm_json(messages):
    last_error = None

    # Try twice: sometimes the model returns broken JSON
    for _ in range(2):
        response = client.chat.completions.create(
            model=model,
            messages=messages,
            response_format={"type": "json_object"},
            temperature=0,  # same input -> (almost) same output
            # "low" reasoning = much faster answers for simple extraction tasks.
            # Sent through extra_body so it works with any groq package version.
            extra_body={"reasoning_effort": "low"},
        )
        try:
            return json.loads(response.choices[0].message.content)
        except (json.JSONDecodeError, TypeError) as e:
            last_error = e

    raise ValueError(f"AI returned invalid JSON: {last_error}")


# ---------------------------------------------------------------
# 1) Parse the job description
# ---------------------------------------------------------------
JOB_SYSTEM_PROMPT = f"""
You are an expert HR assistant.

Your job is to analyze job descriptions and extract
structured information from them.

Return ONLY valid JSON matching this schema:

{jobd_schema}
IMPORTANT:
Do NOT return the schema itself.
Do NOT return fields like "properties", "title" or "type".
Fill the schema with actual information extracted from the job description.

If minimum experience is not mentioned, return null.
If information for a list is missing, return an empty list.
Do not invent information.
"""


@lru_cache(maxsize=64)
def parse_job(jd_text: str) -> JobD:
    # Cached: in recruiter mode the same JD is reused for every resume
    messages = [
        {"role": "system", "content": JOB_SYSTEM_PROMPT},
        {"role": "user", "content": f"Analyze the following job description:\n\n{jd_text}"},
    ]
    return JobD(**ask_llm_json(messages))


# ---------------------------------------------------------------
# 2) Parse the resume
# ---------------------------------------------------------------
RESUME_SYSTEM_PROMPT = f"""
You are an expert resume parser.

Extract information from the resume based on its meaning,
not only based on exact section headings.

Different resumes may use different headings.

For example:
- Experience
- Professional Experience
- Work History
- Employment
- Internships

These may all contain relevant experience.

Skills may also appear in the skills section, work experience,
internships or projects.

Return ONLY valid JSON matching this schema:

{resume_schema}

Important rules:

1. Do not invent information.
2. If a value is not available, return null.
3. If a list has no information, return an empty list.
4. Include internships inside experiences.
5. Extract skills mentioned across the entire resume.
6. Do NOT return the schema itself, return actual extracted values.
"""


def parse_resume(resume_text: str) -> Resume:
    messages = [
        {"role": "system", "content": RESUME_SYSTEM_PROMPT},
        {"role": "user", "content": f"Parse the following resume:\n\n{resume_text}"},
    ]
    return Resume(**ask_llm_json(messages))


# ---------------------------------------------------------------
# 3) Match score
# ---------------------------------------------------------------
def final_score(job: JobD, resume: Resume) -> MatchResult:
    prompt = f"""
    You are an HR recruiter.

    Compare the candidate's resume with the job description.

    JOB DESCRIPTION:
    {job.model_dump_json(indent=2)}

    CANDIDATE RESUME:
    {resume.model_dump_json(indent=2)}

    Return ONLY valid JSON matching this schema:

    {match_schema}

    Do NOT return the schema itself. Fill it with real values:

    - score: overall match percentage from 0 to 100
    - matching_skills: skills from the job's required and preferred skills that the
      candidate has (look at skills, projects, experiences and certifications)
    - missing_skills: skills from the job's required and preferred skills that the
      candidate does not have
    - experience_met: true if the experience requirement is met, else false
    - verdict: a short final verdict (2-3 sentences)

    Rules:
    - Every skill listed in the job's required_skills must appear in EITHER
      matching_skills OR missing_skills. Do not leave both lists empty when the
      job lists skills.
    - The score must agree with the two lists. Many missing required skills means a
      lower score.
    - Be honest and do not invent information.
    """
    messages = [{"role": "user", "content": prompt}]
    result = MatchResult(**ask_llm_json(messages))

    # Keep the score between 0 and 100
    result.score = max(0.0, min(100.0, result.score))

    # Safety net: if the AI returned empty skill lists, build them in code
    if not result.matching_skills and not result.missing_skills and job.required_skills:
        result.matching_skills, result.missing_skills = fallback_skill_lists(job, resume)

    return result


def fallback_skill_lists(job: JobD, resume: Resume):
    """Compare the job's required skills with the whole resume (whole-word match)."""
    parts = [*resume.skills, *resume.projects, *resume.certifications, *resume.education]
    for exp in resume.experiences:
        parts.append(exp.description or "")
        parts.extend(exp.skills_used)
    blob = " ".join(str(p) for p in parts).lower()

    matching, missing = [], []
    for skill in job.required_skills:
        pattern = r"(?<![a-z0-9+#])" + re.escape(skill.strip().lower()) + r"(?![a-z0-9+#])"
        (matching if re.search(pattern, blob) else missing).append(skill)
    return matching, missing


# ---------------------------------------------------------------
# File readers (PDF / DOCX)
# ---------------------------------------------------------------
def read_pdf(file):
    reader = PdfReader(file)
    text = ""
    for page in reader.pages:
        page_text = page.extract_text()
        if page_text:
            text += page_text + "\n"
    return text


def read_docx(file):
    document = Document(file)
    text = ""
    for paragraph in document.paragraphs:
        if paragraph.text.strip():
            text += paragraph.text + "\n"

    for table in document.tables:
        for row in table.rows:
            for cell in row.cells:
                if cell.text.strip():
                    text += cell.text + "\n"
    return text


# ---------------------------------------------------------------
# FastAPI app
# ---------------------------------------------------------------
app = FastAPI(title="Resume Screener AI Service")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/analyze")
def analyze(resume: UploadFile = File(...), job_description: str = Form(...)):
    ext = Path(resume.filename or "").suffix.lower()

    try:
        if ext == ".pdf":
            text = read_pdf(resume.file)
        elif ext == ".docx":
            text = read_docx(resume.file)
        else:
            return {"error": "Only PDF or DOCX allowed"}
    except Exception:
        return {"error": "Could not read the resume file (it may be corrupt or protected)."}

    if not text.strip():
        return {"error": "No text found in the resume (it may be a scanned or image PDF)."}

    print(f"[analyze] file={resume.filename} resume_chars={len(text)}", flush=True)

    try:
        # The job and the resume do not depend on each other,
        # so both are parsed at the same time (saves one full AI call of waiting).
        with ThreadPoolExecutor(max_workers=2) as pool:
            job_future = pool.submit(parse_job, job_description.strip())
            resume_future = pool.submit(parse_resume, text)
            job = job_future.result()
            parsed = resume_future.result()

        # Debug logs (visible in the Render logs)
        print(f"[analyze] job role={job.role!r} required_skills={job.required_skills}", flush=True)
        print(f"[analyze] resume name={parsed.name!r} skills={parsed.skills}", flush=True)

        # If nothing useful was found in the resume, do not invent a score
        if not parsed.skills and not parsed.projects and not parsed.experiences:
            return {"error": "Could not find skills or experience in this resume. Try a text-based PDF or a DOCX file."}

        result = final_score(job, parsed)
        print(
            f"[analyze] score={result.score} matching={len(result.matching_skills)} missing={len(result.missing_skills)}",
            flush=True,
        )
    except Exception as e:
        return {"error": f"AI processing failed: {e}"}

    return {
        "candidate_name": parsed.name,
        "job_role": job.role,
        **result.model_dump(),
    }