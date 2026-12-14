## Domain-driven design

Every repository names things in one shared language. The rules after the first apply to application code; configuration and infrastructure repositories follow only the first.

- **Ubiquitous language.** Name types, functions, tests, UI states, issues and config keys with the terms in the repository's `GLOSSARY.md` and its ADRs. Don't drift to a synonym the glossary avoids. A missing or fuzzy term is settled in the glossary (the `domain-modeling` skill) before it spreads into code.
- **Bounded contexts.** A repository is one context with one root `GLOSSARY.md` until two parts use the same word for different things; then each context gets its own glossary, and a context map says how they relate.
- **A domain core free of frameworks and I/O.** Business rules live in plain modules that import no HTTP, SQL, UI framework, browser or platform API, file system, clock or network client.
- **I/O enters through the constructor or the parameter list.** Repositories, API clients, storage, clocks and platform wrappers are passed in as interfaces, so the core runs in unit tests on fakes with no database or network.
- **Edges stay thin.** HTTP handlers, CLI entry points, UI components, workers and scripts translate input into domain calls and results into output. A rule found in an edge is moved into the core.
- **Legacy code shrinks as you touch it.** When a change lands in a file that mixes rules with wiring, pin the behaviour you touch with tests, then move that rule into the core; leave the rest for its own change.
- **Plain stays plain.** A CRUD endpoint, a static view or a thin script gets no service layer for its own sake. Tactical patterns (aggregates, entities, value objects, domain events) are used where the domain is complex enough to need them, not by default.
