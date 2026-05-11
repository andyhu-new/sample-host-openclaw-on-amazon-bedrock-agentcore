# Workshop Data Seeding

## Overview

On first session init, seed a set of lab/training files into each user's S3-backed workspace so they are immediately available inside the container at `$HOME/.openclaw/workshop_data/`.

## Behaviour

- Files in `bridge/lab-data/` are bundled into the container image at `/app/lab-data/`
- On every session init, after `restoreWorkspace()` completes, `seedTrainingData(namespace)` is called
- Each file is uploaded to `s3://BUCKET/{namespace}/.openclaw/workshop_data/{filename}` if it does not already exist (idempotent — uses `HeadObject` check)
- On subsequent cold starts, `restoreWorkspace()` pulls the files back to `$HOME/.openclaw/workshop_data/` automatically (they are under the `.openclaw/` prefix)

## S3 Key Structure

```
{namespace}/
  .openclaw/
    workshop_data/
      SKILL_data_analyst.md
      ai_unicorns.csv
```

## Files Changed

| File | Change |
|---|---|
| `bridge/Dockerfile` | `COPY lab-data /app/lab-data` added after `CLAUDE.md` copy |
| `bridge/workspace-sync.js` | `seedTrainingData(namespace)` function added and exported |
| `bridge/agentcore-contract.js` | `seedTrainingData()` chained after `restoreWorkspace()` in `init()` |

## Constraints

- Seeding is non-blocking (runs in background, errors are warned not thrown)
- Only runs when `S3_USER_FILES_BUCKET` and `EXECUTION_ROLE_ARN` are set (scoped credentials must be available)
- Files are never overwritten — users can modify their copy without it being reset on next session
- Adding new lab files requires a container image rebuild and version bump (`image_version` in `cdk.json`)
