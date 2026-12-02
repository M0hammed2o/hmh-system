/**
 * Unit tests for the pure functions the UI depends on.
 *
 * This project had no test runner at all, which is how a statement parser
 * that read a document number into a monetary amount -- turning R5 750 into
 * R401 million and a page of ordinary lines into a R1.86 billion total --
 * reached a browser. It was caught by a person noticing an absurd number.
 *
 * Deliberately narrow: no jsdom, no component rendering, no testing-library.
 * What is worth covering here is the money arithmetic and the parsing, which
 * are plain functions, and the rendered behaviour is already covered by the
 * Playwright specs in tests/audit against a real backend. A DOM emulator
 * would add a large dependency surface to test things the browser suite
 * tests for real.
 */
import { defineConfig } from "vitest/config";
import path from "path";

export default defineConfig({
  resolve: {
    alias: {
      "@": path.resolve(__dirname, "./src"),
    },
  },
  test: {
    // `node`, not `jsdom`: see above.
    environment: "node",
    include: ["src/**/*.test.ts", "src/**/*.test.tsx"],
    // The Playwright specs live in tests/ and are run by `npm run test:pwa`
    // and friends; vitest must not try to collect them.
    exclude: ["tests/**", "node_modules/**", "dist/**"],
    reporters: ["default"],
  },
});
