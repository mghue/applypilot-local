# Local setup

This copy runs in its own Python 3.13 environment. Settings, resumes, the job database, and generated documents live in `data/` alongside this file.

Your resume and search preferences are already configured. To check the installation, open Terminal in this folder and run:

```sh
./applypilot doctor
```

The installed Chrome, Node.js, and Codex CLI are used for browser applications. Codex is selected as the application backend. AI enrichment, tailoring, and cover letters still need an LLM API key or a configured local endpoint; edit `data/.env` locally. `Setup.command` runs the full setup wizard if you want to replace this configuration later.

After completing personal configuration:

```sh
./applypilot run --dry-run
./applypilot run
./applypilot review
```

The separate `./applypilot apply` command can submit job applications. Installation does not run it. Review job selections and your profile before invoking it.

Your resume PDF and extracted text are installed in `data/`. The profile contains facts from the resume and your full-time preference; work authorization, salary, availability date, and demographic fields are unset. Searches cover software engineer, backend engineer, and AI engineer roles in the US and Switzerland, including remote. The role titles are starting assumptions based on your resume.

To finish AI configuration without re-entering your profile, edit `data/.env` locally and supply your provider key. Do not run the full wizard unless you want to replace the current configuration. No searches or job applications have been submitted.

Local source adjustments make the title allowlist configurable and allow disabling the archive's additional finance-firm searches. Your configuration uses software titles and disables those extra searches.

The search now includes both full-time new graduate roles (including 2027 graduate searches) and experienced individual-contributor roles, including suitable senior openings. Scoring receives these preferences for every supported backend and checks graduation windows, start dates, explicit experience limits, and remote country restrictions. Your expected M.S. graduation remains May 2027; availability and work authorization remain unconfirmed.

Installation verification: all 50 bundled tests pass, the CLI starts, JobSpy imports, and `pip check` reports no broken requirements. Playwright Chromium is installed locally. Browser/PDF execution could not be verified inside the Codex shell sandbox because macOS denied Chromium's Mach port registration; run browser stages from Terminal.
