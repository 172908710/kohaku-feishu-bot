// Adapted from kt-qqbot v0.3.2 (Apache-2.0): the SDK mock alias and test paths.
import { fileURLToPath, URL } from "node:url"
import { defineConfig } from "vitest/config"

export default defineConfig({
  resolve: {
    alias: {
      "@kohakuterrarium/ui-sdk": fileURLToPath(new URL("./ui/test/kt-sdk/sdk-mock.js", import.meta.url)),
      vue: "vue/dist/vue.esm-bundler.js",
    },
  },
  test: { environment: "jsdom", include: ["ui/test/**/*.test.js"] },
})
