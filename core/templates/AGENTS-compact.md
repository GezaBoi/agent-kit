## Agent operating model

- Label each new agent `role=<exact Paseo profile name>`.
- Before acting, read the [universal rules]({guide}#universal-rules) through Project overlay. Follow the startup routing to read the single skill for your assigned role. The remaining guide sections are lookup indexes.
- Run long or verbose commands with `agent-kit run-quiet -- <command>`.
- If `agent-kit` is missing from PATH, see the fallback in the guide.
{safety}
