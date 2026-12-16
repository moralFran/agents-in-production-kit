"""router.py: which prompts point to which skill, opting out, the hook contract in both tools, failing open."""
import json
import runpy
import shutil
import unittest
from unittest import mock

from helpers import KIT, RepoCase

ROUTER = KIT / "plugins" / "core" / "skills" / "skill-router" / "scripts" / "router.py"
ROUTED = [
    ("corrige esse bug no checkout, o total sai negativo", "bug-fix"),
    ("the login is broken since yesterday", "bug-fix"),
    ("faz o review da minha PR antes do merge", "pr-review"),
    ("review this branch please", "pr-review"),
    ("quero implementar a nova tela de pagamentos", "spec-first"),
    ("passa um handoff pro codex continuar", "project-memory"),
    ("gera o html interativo com os fluxos afetados desse commit", "change-explorer"),
    ("reescreve esse texto mais curto", "unslop"),
    ("revisa o código dessa branch antes do merge", "pr-review"),
    ("o checkout parou de funcionar depois do deploy", "bug-fix"),
    ("tem um bug no login, corrige", "bug-fix"),
    ("adiciona uma feature de cupom no checkout", "spec-first"),
    ("coloca isso nos learnings", "project-memory"),
    ("o login não está funcionando", "bug-fix"),
    ("corrija o erro no checkout", "bug-fix"),
    ("the app crashes on startup, please fix it", "bug-fix"),
    ("o pagamento não tá funcionando desde ontem", "bug-fix"),
    ("o app crashou no login, corrige", "bug-fix"),
    ("o teste falhou de novo, conserta", "bug-fix"),
]
# Synthetic cases for broad keywords and non-action requests: no skill should be named.
NOT_A_SKILL = ["Review this project overview", "vou revisar o resumo amanhã", "o review do vídeo fica para a próxima semana",
               "a revisão final do relatório ainda está pendente", "o próximo artigo vai explicar PR reviews?",
               "o preparo do exemplo teve uma falha",
               "a legenda apresentou uma regressão na versão de demonstração", "há um erro de digitação no rótulo",
               "quero mudar a feature da imagem de capa", "envie a spec para a pessoa responsável pela revisão",
               "explique a função deste código de exemplo", "this example will not work with the previous API, use the current version",
               "qual é o tamanho deste diff?"]
QUIET = ["renomeia essa variável, sem skill", "just do it: rename x to y", "não precisa de skill, só responde",
         "fix the typo, no skills"]


class Router(RepoCase):
    def hook(self, event, prompt=None, codex=False):
        env = dict(self.env)
        if codex:
            env["PLUGIN_ROOT"] = "/fake/plugin/root"
        payload = {"session_id": "s1", "cwd": str(self.repo), **({"prompt": prompt} if prompt is not None else {})}
        r = self.run_script(ROUTER, "hook", event, stdin=json.dumps(payload), env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)["hookSpecificOutput"] if r.stdout.strip() else None

    def test_prompts_point_to_the_skill_that_fits(self):
        for prompt, skill in ROUTED:
            with self.subTest(prompt=prompt):
                out = self.hook("prompt", prompt)
                self.assertEqual(out["hookEventName"], "UserPromptSubmit")
                self.assertIn(f"`core:{skill}`", out["additionalContext"])

    def test_broad_words_alone_do_not_name_a_skill(self):
        for prompt in NOT_A_SKILL:
            with self.subTest(prompt=prompt):
                out = self.hook("prompt", prompt)
                self.assertNotIn("core:", out["additionalContext"], prompt)

    def test_other_prompts_get_the_short_reminder(self):
        out = self.hook("prompt", "qual o tamanho da janela de contexto?")
        self.assertIn("if an available skill fits", out["additionalContext"])

    def test_the_user_can_opt_out_for_one_request(self):
        for prompt in QUIET:
            with self.subTest(prompt=prompt):
                self.assertIsNone(self.hook("prompt", prompt))

    def test_the_user_can_opt_out_of_one_skill(self):
        out = self.hook("prompt", "faz o review mas sem pr-review, só me diz o que acha")
        self.assertNotIn("core:pr-review", out["additionalContext"])

    def test_one_routes_read_per_invocation(self):
        router = runpy.run_path(str(ROUTER))
        routes = ROUTER.parents[1] / "routes.json"
        with mock.patch.object(type(routes), "read_text", return_value=routes.read_text()) as read:
            self.assertIn("pr-review", router["prompt_text"]("review this branch please"))
            read.assert_called_once()

    def test_catalog_is_compact_in_both_runtimes(self):
        for codex in (False, True):
            for event, limit in (("session-start", 600), ("subagent-start", 1000)):
                text = self.hook(event, codex=codex)["additionalContext"]
                self.assertLess(len(text), limit)
                self.assertIn("project-memory", text)
                self.assertNotIn("SKILL.md", text)

    def test_session_start_lists_the_kit_skills_with_the_rule(self):
        text = self.hook("session-start")["additionalContext"]
        for name in ("pr-review", "bug-fix", "spec-first", "project-memory", "change-explorer", "unslop"):
            self.assertIn(f"`core:{name}`", text)
        self.assertNotIn("skill-router`", text)
        self.assertIn("Skip a skill only when the user says so", text)

    def test_subagents_get_the_rules_and_the_catalog(self):
        for codex in (False, True):
            out = self.hook("subagent-start", codex=codex)
            self.assertEqual(out["hookEventName"], "SubagentStart")
            text = out["additionalContext"]
            self.assertIn("the main agent's rules apply to you unchanged", text)
            self.assertIn("root AGENTS.md", text)
            self.assertIn("bug-fix", text)

    def test_the_plugin_registers_the_subagent_hooks(self):
        hooks = json.loads((KIT / "plugins" / "core" / "hooks" / "hooks.json").read_text())["hooks"]
        commands = [h["command"] for group in hooks["SubagentStart"] for h in group["hooks"]]
        self.assertTrue(any("router.py\" hook subagent-start" in c for c in commands))
        self.assertTrue(any("memory.py\" hook subagent-start" in c for c in commands))

    def test_codex_gets_skill_names_it_understands(self):
        out = self.hook("prompt", "corrige esse bug", codex=True)
        self.assertIn("the `bug-fix` skill", out["additionalContext"])
        self.assertNotIn("core:", out["additionalContext"])

    def test_a_repository_can_turn_routing_off(self):
        self.write(".agent-kit/project.md", (self.repo / ".agent-kit/project.md").read_text()
                   .replace("language: en", "language: en\nskill_routing: false"))
        self.assertIsNone(self.hook("session-start"))
        self.assertIsNone(self.hook("subagent-start"))
        self.assertIsNone(self.hook("prompt", "corrige esse bug"))

    def test_a_quoted_false_turns_routing_off(self):
        self.write(".agent-kit/project.md", (self.repo / ".agent-kit/project.md").read_text()
                   .replace("language: en", 'language: en\nskill_routing: "false"'))
        self.assertIsNone(self.hook("prompt", "corrige esse bug"))

    def test_measure_counts_each_prompt_and_skips_non_strings(self):
        prompts = self.tmp / "prompts.json"
        prompts.write_text(json.dumps(["corrige esse bug", "corrige esse bug", "bom dia", 42, None]))
        r = self.run_script(ROUTER, "measure", str(prompts))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("skipped 2 entries that are not strings", r.stdout)
        self.assertIn("3 prompts; 2 (67%) name a skill", r.stdout)
        prompts.write_text(json.dumps({"not": "a list"}))
        self.assertEqual(self.run_script(ROUTER, "measure", str(prompts)).returncode, 2)

    def test_bad_input_never_blocks_the_prompt(self):
        r = self.run_script(ROUTER, "hook", "prompt", stdin="{not json")
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stdout.strip(), "")

    def test_a_broken_router_never_blocks_but_is_reported(self):
        plugin = self.tmp / "core"                                        # a copy, so the kit's own file stays whole
        shutil.copytree(KIT / "plugins" / "core", plugin, ignore=shutil.ignore_patterns("__pycache__"))
        (plugin / "skills" / "skill-router" / "routes.json").write_text("{broken")
        router = plugin / "skills" / "skill-router" / "scripts" / "router.py"
        payload = json.dumps({"session_id": "s1", "cwd": str(self.repo), "prompt": "corrige esse bug"})
        r = self.run_script(router, "hook", "prompt", stdin=payload)
        self.assertEqual(r.returncode, 0, r.stderr)                       # the prompt goes through
        out = json.loads(r.stdout)
        self.assertIn("skill-router hook failed", out["systemMessage"])   # the user sees it
        self.assertEqual(out["hookSpecificOutput"]["hookEventName"], "UserPromptSubmit")
        self.assertIn("Tell the user", out["hookSpecificOutput"]["additionalContext"])          # and the agent
        r = self.run_script(router, "hook", "session-start", stdin=payload)                    # needs no routes
        self.assertIn("This kit's skills", json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"])


if __name__ == "__main__":
    unittest.main()
