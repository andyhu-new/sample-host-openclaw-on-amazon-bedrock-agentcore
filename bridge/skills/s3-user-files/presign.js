#!/usr/bin/env node
/**
 * presign_user_file — Generate a presigned S3 URL for a user's file.
 * Usage: node presign.js <user_id> <s3_key_or_filename> [expires_seconds]
 *
 * <s3_key_or_filename> can be:
 *   - A simple filename (e.g. "notes.txt")         → key = {user_id}/notes.txt
 *   - A full S3 key starting with "{user_id}/"     → used as-is (validated)
 *     e.g. "telegram_123/.openclaw/data/file.csv"
 *
 * Default expiry: 3600 seconds (1 hour). Max: 604800 (7 days).
 */
const { S3Client, GetObjectCommand } = require("@aws-sdk/client-s3");
const { getSignedUrl } = require("@aws-sdk/s3-request-presigner");
const { BUCKET, REGION, buildKey, validateUserId, validateBucket, sanitize } = require("./common");

async function main() {
  const userId = process.argv[2];
  const pathArg = process.argv[3];
  const expiresIn = parseInt(process.argv[4] || "3600", 10);

  validateUserId(userId);
  validateBucket();

  if (!pathArg) {
    console.error("Error: s3_key_or_filename argument is required.");
    process.exit(1);
  }

  if (isNaN(expiresIn) || expiresIn < 1 || expiresIn > 604800) {
    console.error("Error: expires_seconds must be between 1 and 604800.");
    process.exit(1);
  }

  const prefix = sanitize(userId) + "/";
  let key;
  if (pathArg.startsWith(prefix)) {
    // Full S3 key — validate it stays within the user's namespace
    key = pathArg;
  } else {
    // Simple filename — use standard buildKey (sanitized)
    key = buildKey(userId, pathArg);
  }

  const client = new S3Client({ region: REGION });
  const command = new GetObjectCommand({ Bucket: BUCKET, Key: key });
  const url = await getSignedUrl(client, command, { expiresIn });
  console.log(url);
}

main().catch((err) => {
  console.error(`Error: ${err.message}`);
  process.exit(1);
});
