const { test } = require("node:test");
const assert = require("node:assert/strict");
const { resolveLanguage, translate } = require("../yaml_manager/static/i18n.js");
test("browser language and explicit choice", () => {
  assert.equal(resolveLanguage(null, ["de-DE"]), "de");
  assert.equal(resolveLanguage(null, ["en-GB"]), "en");
  assert.equal(resolveLanguage(null, ["fr-FR"]), "en");
  assert.equal(resolveLanguage("en", ["de-DE"]), "en");
  assert.equal(resolveLanguage("de", ["en-GB"]), "de");
});
test("known labels only", () => {
  assert.equal(translate("Speichern", "de"), "Speichern");
  assert.equal(translate("Speichern", "en"), "Save");
  assert.equal(translate("light.wohnzimmer", "en"), "light.wohnzimmer");
  assert.equal(translate("constructor", "en"), "constructor");
});
