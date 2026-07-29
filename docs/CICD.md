# Farmin Trap (Desktop) — CI/CD

GitHub Actions builds the Windows portable app and can publish Releases.

## Automatic builds (CI)

Push or PR to `main` → Windows runner:

1. Install Python deps  
2. PyInstaller one-file exe  
3. Upload artifacts (`WhiskeyMikesFarminTrap.exe`, zip, `latest.json`)

## Releases (CD)

1. Bump `APP_VERSION_CODE` / `APP_VERSION_NAME` in `updater.py`  
2. Commit & push to `main`  
3. Tag and push:

```bash
git tag v1.5.50
git push origin v1.5.50
```

That creates a GitHub Release with the same asset names the in-app updater already expects.

## Manual

Actions → **Desktop CI/CD** → **Run workflow**
