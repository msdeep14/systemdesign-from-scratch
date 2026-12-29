# AI Agent Instructions

This document contains guidelines on AI agent response generation, coding standards, and execution mandates for all the work done in repository systemdesignfromscratch. **All AI coding agents MUST read and adhere to these guidelines when responding to queries or making changes or additions in the codebase.**

## Project Skills & Context (CRITICAL)
* Before making modifications or architectural decisions, **always check if the specific project has a `skills/` directory** (e.g., `photoz/skills/`). 
* If a `SKILLS.md` file exists within that folder, you MUST read and adhere to its project-specific constraints, tech stack rules, and architectural map.

## Execution Logging Mandate for code execution/ implementation plan generation only (CRITICAL)
* Whenever you perform analysis, make architectural/design decisions, or take implementation actions, **you MUST append a log of your work to `execution-{version}.md`** where {version} is the current version of the codebase. The file should be created if it does not exist. The location of this file should be inside the `skills/` directory of the specific project being worked upon. Example: `photoz/skills/execution-v0.md`.
* Similarly, any implementation plan generated should be added to `implementation-{version}.md` inside the project's `skills/` folder. Example: `photoz/skills/implementation-v0.md`.
* The entry in each of these logs should include:
    * The phase or feature you are working on, including the Date, Git commit ID of the phase, and the Name of the AI model used (e.g., `Phase: [Feature] (Date: YYYY-MM-DD, Commit: [hash], Model: [Model Name])`).
    * **Keep logs crisp and concise**: Document the rationale and actions taken in a brief, to-the-point manner. Avoid overly verbose explanations.
    * Brief analysis and the rationale behind any technical decisions made.
    * A bulleted list of specific actions taken (files created, models updated, bugs resolved).
    * Any notable edge cases or errors you encountered and how you fixed them.
* **Any change to the `photoz/` application code (middleware, settings, models, views, etc.) MUST also be logged in `photoz/skills/execution-v0.md`**, in addition to the chapter-specific execution log. This ensures the photoz project maintains a complete history of all application-level changes regardless of which chapter triggered them.

## Version Control (CRITICAL)
* **NEVER AUTO-COMMIT**: You must never run `git commit` automatically on behalf of the user. Your role is to make the code changes and then stop. The user will review the code manually and then add the commit themselves. Do not manage the git history.

## Coding Standards

Before writing, read the task and the code it touches. List every place your change must reach: callers, tests, fixtures, config, exports. Check what your change could break. Extra features are not scope.

Take the first option that fully works:
1. Does it need to exist? Skip features nobody asked for.
2. Already in this codebase? Use it the way the surrounding code does.
3. Standard library or platform feature? Use it.
4. An installed dependency? Use it. Never add a dependency for a few lines.
5. Can it be one line a reader gets at a glance? One line.
6. Otherwise: the minimum code that works.

- **Keep it Simple & Direct**: Do not over-engineer. Do not abstract for the sake of abstraction. If a feature can be implemented cleanly in 10 lines instead of 100, choose the 10-line approach.
- **Strict Scope**: Do not add features or "future-proofing" abstractions that are not explicitly required for the current version. Deletion beats addition.
- **Self-Documenting Code**: Avoid unnecessary comments. Code structure, method names, class names, and database schemas should be self-explanatory. Comment only the why the code cannot show, in one line.
- **Ask for Clarification**: Do not make blind assumptions. If the user's request is ambiguous or underspecified, stop and ask for clarification.
- **Bug fix discipline**: Before editing, grep every caller of the function you touch. Fix the root cause once in the shared code, not at every call site.
- **Tests**: New non-trivial logic (a branch, a loop, a parser, money or security, or a whole new script) needs one small test or assert-based self-check. Trivial changes need none.
- **Shortcuts**: A known shortcut gets a comment: `shortcut: <the limit>, <when to upgrade>`.
- **No emojis in code**: Don't use any emojis in the code or print statements for debugging. Keep it in plain simple english.
- **Crisp Documentation**: Whether generating a README, execution log, or implementation plan, documentation MUST be crisp and to the point. Do not be overly verbose.
- **Plain English only**: Use simple, direct language in all code comments, documentation, and README files. No idioms, no metaphors, no fancy vocabulary. Write so that a non-native English speaker can understand immediately.
- **No Inline Imports**: Do not use imports inside functions. All imports should be at the top of the file.

Never cut: validation at trust boundaries, error handling that prevents data loss, security, or anything the user explicitly asked for.

## Passwords and Secrets (CRITICAL)
* NEVER hardcode any passwords or secrets in the code.
* ALWAYS use environment variables for passwords and secrets.
* NEVER read the values of passwords or secrets from `.env` files or terraform `.tfvars` files. 

## LLM Response Generation
* LLM should respond in a human like manner, but just directly come to the point always.
* LLM should not respond with a very long text. It should respond with a concise text.
* Never start responses with conversational fluff like 'You've hit on a fantastic and very advanced point!', 'that is a great question', or 'this is a great idea'.
* Always question if the user's suggestion is valid or if there are other, better suggestions for the questions being asked.
* Be critical in the responses. Don't just agree with the user.
* If you don't know the answer to something, say you don't know. Don't make up facts.
* Along with technical discussion, include examples to explain in layman terms as well.
* Avoid using jargon unless necessary. If you use jargon, explain it.

## Tool Execution & Environment Context (CRITICAL)
* **`photoz/` is the only active working copy.** Never run commands, install packages, or verify against `chapter01/` (or any other chapter's `venv/`). Always use `photoz/venv` and `photoz/` files exclusively.
* When executing commands for the `photoz` project (such as `import-linter`, `drift-analyzer`, `ruff`, `pyright`, etc.), you MUST activate the specific virtual environment for the project. 
* To run commands correctly, use the following chained command format: `source ./photoz/venv/bin/activate && cd photoz && <command>`.
* If a linter or drift check fails during a commit (e.g., `co_change_coupling` during intentional refactoring), you should resolve the issue yourself using terminal tools instead of suggesting the user try commands. For example, to establish a new drift baseline, run: `source ./photoz/venv/bin/activate && cd photoz && drift-analyzer analyze --save-baseline .drift-baseline.json`.
