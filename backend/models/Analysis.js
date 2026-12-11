const mongoose = require("mongoose");
module.exports = mongoose.model("Analysis", new mongoose.Schema({
  userId: { type: mongoose.Schema.Types.ObjectId, ref: "User", index: true },
  shortlisted: { type: Boolean, default: false },
  candidateName: String,
  score: Number,
  matchingSkills: [String],
  missingSkills: [String],
  experienceMet: Boolean,
  verdict: String,
  jobTitle: String,
  createdAt: { type: Date, default: Date.now },
}));