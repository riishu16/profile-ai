const mongoose = require("mongoose");

module.exports = mongoose.model("User", new mongoose.Schema({
  email: { type: String, required: true, unique: true },
  passwordHash: { type: String, required: true },
  resetHash: String,
  resetExpires: Date,
  resetAttempts: Number,
}));
