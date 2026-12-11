require("dotenv").config();
const path = require("path");
const express = require("express");
const cors = require("cors");
const multer = require("multer");
const mongoose = require("mongoose");
const bcrypt = require("bcryptjs");
const jwt = require("jsonwebtoken");
const crypto = require("crypto");
const nodemailer = require("nodemailer");
const rateLimit = require("express-rate-limit");
const Analysis = require("./models/Analysis");
const User = require("./models/User");

for (const name of ["MONGO_URI", "AI_URL", "JWT_SECRET", "INTERNAL_KEY"]) {
  if (!process.env[name]) throw new Error(`${name} missing in .env`);
}

const app = express();
const upload = multer({ storage: multer.memoryStorage(), limits: { fileSize: 5 * 1024 * 1024 } });
app.use(cors());
app.use(express.json());
app.set("trust proxy", 1); // needed on Render and similar hosts

app.use(express.static(path.join(__dirname, "..", "frontend")));

mongoose
  .connect(process.env.MONGO_URI)
  .then(() => console.log("MongoDB connected"))
  .catch((err) => console.error("MongoDB error:", err.message));

async function callAI(file, jd) {
  const form = new FormData();
  form.append("resume", new Blob([file.buffer]), file.originalname);
  form.append("job_description", jd);

  const res = await fetch(`${process.env.AI_URL}/analyze`, {
    method: "POST",
    body: form,
    headers: { "x-internal-key": process.env.INTERNAL_KEY },
    signal: AbortSignal.timeout(120000),
  });
  if (!res.ok) throw new Error("AI service error");

  const data = await res.json();
  if (data.error) throw new Error(data.error);
  return data;
}

async function saveResult(d, userId) {
  return Analysis.create({
    userId,
    candidateName: d.candidate_name,
    jobTitle: d.job_role,
    score: d.score,
    matchingSkills: d.matching_skills,
    missingSkills: d.missing_skills,
    experienceMet: d.experience_met,
    verdict: d.verdict,
  });
}

app.get("/health", (_, res) => res.json({ status: "ok" }));

// ---------- Auth ----------
const authLimit = rateLimit({ windowMs: 15 * 60 * 1000, limit: 20, message: { error: "Too many attempts. Try later." } });
const aiLimit = rateLimit({ windowMs: 15 * 60 * 1000, limit: 15, message: { error: "Too many analyses. Try later." } });

const makeToken = (user) => jwt.sign({ id: user.id }, process.env.JWT_SECRET, { expiresIn: "1d" });

app.post("/api/register", authLimit, async (req, res) => {
  try {
    const email = String(req.body?.email || "").trim().toLowerCase();
    const password = String(req.body?.password || "");
    if (!email.includes("@") || password.length < 8) {
      return res.status(400).json({ error: "Enter a valid email and a password of 8+ characters." });
    }
    const user = await User.create({ email, passwordHash: await bcrypt.hash(password, 10) });
    res.json({ token: makeToken(user) });
  } catch (e) {
    res.status(400).json({ error: e.code === 11000 ? "Email already registered." : "Could not register." });
  }
});

app.post("/api/login", authLimit, async (req, res) => {
  try {
    const user = await User.findOne({ email: String(req.body?.email || "").trim().toLowerCase() });
    const ok = user && (await bcrypt.compare(String(req.body?.password || ""), user.passwordHash));
    if (!ok) return res.status(401).json({ error: "Wrong email or password." });
    res.json({ token: makeToken(user) });
  } catch (e) {
    res.status(500).json({ error: "Could not log in." });
  }
});

// ---------- Forgot password ----------
const mailer = nodemailer.createTransport({
  service: "gmail",
  auth: { user: process.env.EMAIL_USER, pass: process.env.EMAIL_PASS },
});
const forgotLimit = rateLimit({ windowMs: 15 * 60 * 1000, limit: 5, message: { error: "Too many requests. Try later." } });
const emailOf = (req) => String(req.body?.email || "").trim().toLowerCase();

app.post("/api/forgot", forgotLimit, async (req, res) => {
  if (!process.env.EMAIL_USER || !process.env.EMAIL_PASS) {
    return res.status(503).json({ error: "Password reset email is not set up." });
  }
  try {
    const user = await User.findOne({ email: emailOf(req) });
    if (user) {
      const code = String(crypto.randomInt(100000, 1000000));
      user.resetHash = await bcrypt.hash(code, 10);
      user.resetExpires = new Date(Date.now() + 10 * 60 * 1000);
      user.resetAttempts = 0;
      await user.save();
      mailer.sendMail({
        from: process.env.EMAIL_USER,
        to: user.email,
        subject: "ProFile AI password reset code",
        text: `Your code is ${code}. It expires in 10 minutes.`,
      }).catch((e) => console.error("Email failed:", e.message));
    }
    // Same reply either way, so nobody can check who has an account
    res.json({ message: "If this email is registered, a code has been sent." });
  } catch (e) {
    res.status(500).json({ error: "Could not send the code." });
  }
});

app.post("/api/reset", authLimit, async (req, res) => {
  try {
    const password = String(req.body?.password || "");
    if (password.length < 8) return res.status(400).json({ error: "Password needs 8+ characters." });
    // Max 5 guesses per code
    const user = await User.findOneAndUpdate(
      { email: emailOf(req), resetExpires: { $gt: new Date() }, resetAttempts: { $lt: 5 } },
      { $inc: { resetAttempts: 1 } }
    );
    if (!user || !(await bcrypt.compare(String(req.body?.code || ""), user.resetHash))) {
      return res.status(400).json({ error: "Wrong or expired code." });
    }
    user.passwordHash = await bcrypt.hash(password, 10);
    user.resetHash = undefined;
    user.resetExpires = undefined;
    await user.save();
    res.json({ token: makeToken(user) });
  } catch (e) {
    res.status(500).json({ error: "Could not reset password." });
  }
});

function auth(req, res, next) {
  try {
    const token = (req.headers.authorization || "").replace("Bearer ", "");
    req.userId = jwt.verify(token, process.env.JWT_SECRET).id;
    next();
  } catch (e) {
    res.status(401).json({ error: "Please log in again." });
  }
}

// ---------- Analysis ----------
async function analyzeOne(file, jd, userId) {
  const data = await callAI(file, jd);
  try {
    const saved = await saveResult(data, userId);
    data.id = saved.id;
  } catch (dbError) {
    console.error("Could not save result:", dbError.message);
  }
  return data;
}

// Candidate mode: 1 resume
app.post("/api/analyze", auth, aiLimit, upload.single("resume"), async (req, res) => {
  try {
    if (!req.file || !req.body.jobDescription) {
      return res.status(400).json({ error: "Please provide both a resume and a job description." });
    }
    res.json(await analyzeOne(req.file, req.body.jobDescription, req.userId));
  } catch (e) {
    res.status(500).json({ error: e.message });
  }
});

// Recruiter mode: up to 20 resumes, 3 at a time
app.post("/api/rank", auth, aiLimit, upload.array("resumes", 20), async (req, res) => {
  try {
    if (!req.files?.length || !req.body.jobDescription) {
      return res.status(400).json({ error: "Please provide resumes and a job description." });
    }
    const results = [];
    for (let i = 0; i < req.files.length; i += 3) {
      const batch = req.files.slice(i, i + 3).map(async (f) => {
        try {
          return { file: f.originalname, ...(await analyzeOne(f, req.body.jobDescription, req.userId)) };
        } catch (e) {
          return { file: f.originalname, error: e.message };
        }
      });
      results.push(...(await Promise.all(batch)));
    }
    results.sort((a, b) => (b.score || 0) - (a.score || 0));
    res.json(results);
  } catch (e) {
    res.status(500).json({ error: e.message });
  }
});

app.get("/api/history", auth, async (req, res) => {
  try {
    res.json(await Analysis.find({ userId: req.userId }).sort({ createdAt: -1 }).limit(50));
  } catch (e) {
    res.status(500).json({ error: e.message });
  }
});

app.patch("/api/analysis/:id/shortlist", auth, async (req, res) => {
  try {
    const doc = await Analysis.findOneAndUpdate(
      { _id: req.params.id, userId: req.userId },
      { shortlisted: Boolean(req.body?.shortlisted) }
    );
    if (!doc) return res.status(404).json({ error: "Not found." });
    res.json({ ok: true });
  } catch (e) {
    res.status(400).json({ error: "Could not update shortlist." });
  }
});

const PORT = process.env.PORT || 5000;
app.listen(PORT, () => console.log(`Server running on port ${PORT}`));