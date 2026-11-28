import { defineConfig, globalIgnores } from "eslint/config";
import { fixupConfigRules } from "@eslint/compat";
import eslint from "@eslint/js";
import jsxA11y from "eslint-plugin-jsx-a11y";
import react from "eslint-plugin-react";
import reactHooks from "eslint-plugin-react-hooks";
import globals from "globals";
import tseslint from "typescript-eslint";

export default defineConfig([
  globalIgnores(["dist/**"]),
  eslint.configs.recommended,
  ...tseslint.configs.recommended,
  // Preserve the existing rule presets while these plugins adopt ESLint 10.
  // Remove each wrapper and its package.json override when the plugin supports ESLint 10.
  ...fixupConfigRules(react.configs.flat.recommended),
  ...fixupConfigRules(react.configs.flat["jsx-runtime"]),
  reactHooks.configs.flat["recommended-latest"],
  ...fixupConfigRules(jsxA11y.flatConfigs.recommended),
  {
    languageOptions: { globals: { ...globals.browser, ...globals.node } },
    settings: { react: { version: "detect" } },
  },
]);
