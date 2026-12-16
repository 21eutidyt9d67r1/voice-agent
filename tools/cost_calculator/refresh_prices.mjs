// Refreshes prices/<region>.json from the Azure Retail Prices API (USD, pay-as-you-go).
// prices.json lists the required meters; each is re-read by exact product, SKU, and
// meter name. Meters a region does not publish are recorded and show as "Needs rate".
// Usage: node refresh_prices.mjs
import { writeFile, mkdir } from "node:fs/promises";
import { readFileSync } from "node:fs";

const API = "https://prices.azure.com/api/retail/prices";
// South India publishes no Voice Live meters, so it keeps using Central India.
export const VOICE_LIVE_FALLBACK = { southindia: "centralindia" };
const NAMES = {
  australiaeast: "Australia East", brazilsouth: "Brazil South", canadacentral: "Canada Central",
  canadaeast: "Canada East", centralindia: "Central India", centralus: "Central US", eastus: "East US",
  eastus2: "East US 2", francecentral: "France Central", germanywestcentral: "Germany West Central",
  italynorth: "Italy North", japaneast: "Japan East", japanwest: "Japan West", koreacentral: "Korea Central",
  northcentralus: "North Central US", norwayeast: "Norway East", southafricanorth: "South Africa North",
  southcentralus: "South Central US", southeastasia: "Southeast Asia", southindia: "South India",
  swedencentral: "Sweden Central", switzerlandnorth: "Switzerland North", uaenorth: "UAE North",
  uksouth: "UK South", westeurope: "West Europe", westus: "West US", westus2: "West US 2", westus3: "West US 3",
};

export function buildSnapshot(template, region, items, retrievedAt) {
  const voiceLiveRegion = VOICE_LIVE_FALLBACK[region] ?? region;
  const meters = [];
  const unpublished = [];
  for (const t of template.meters) {
    const target = t.armRegionName === template.voiceLiveRegion ? voiceLiveRegion : region;
    const matches = items.filter(i => i.armRegionName === target && i.meterName === t.meterName &&
      i.productName === t.productName && (t.skuName == null || i.skuName === t.skuName) && i.type === "Consumption");
    if (matches.length > 1) throw new Error(`${region}: ${matches.length} "${t.meterName}" meters in ${target}.`);
    if (!matches.length) { unpublished.push(t.meterName); continue; }
    const m = matches[0];
    if (m.unitOfMeasure !== t.unitOfMeasure) throw new Error(`${region}: "${t.meterName}" unit ${m.unitOfMeasure} differs from ${t.unitOfMeasure}.`);
    meters.push({ productName: m.productName, skuName: m.skuName, meterName: m.meterName, armRegionName: m.armRegionName,
      ...(t.processingScope ? { processingScope: t.processingScope } : {}), retailPrice: m.retailPrice,
      unitOfMeasure: m.unitOfMeasure, meterId: m.meterId, effectiveStartDate: m.effectiveStartDate });
  }
  return { region, regionName: NAMES[region] ?? region, voiceLiveRegion,
    voiceLiveRegionName: NAMES[voiceLiveRegion] ?? voiceLiveRegion, currency: "USD", retrievedAt, source: API,
    filters: [
      `armRegionName eq '${voiceLiveRegion}' and productName eq 'Azure Speech' and priceType eq 'Consumption'`,
      `armRegionName eq '${region}' and serviceName eq 'Foundry Models' and priceType eq 'Consumption'`,
    ], unpublished, meters };
}

// One meter per line keeps snapshot diffs readable.
export const format = snapshot => JSON.stringify({ ...snapshot, meters: [] }, null, 2)
  .replace('"meters": []', `"meters": [\n${snapshot.meters.map(m => `    ${JSON.stringify(m)}`).join(",\n")}\n  ]`) + "\n";

async function query(filter) {
  const items = [];
  for (let url = `${API}?$filter=${encodeURIComponent(filter)}`; url;) {
    const response = await fetch(url);
    if (!response.ok) throw new Error(`Retail Prices API returned HTTP ${response.status} for ${filter}`);
    const page = await response.json();
    items.push(...page.Items);
    url = page.NextPageLink;
  }
  return items;
}

if (import.meta.url === `file://${process.argv[1]}`) {
  const template = JSON.parse(readFileSync(new URL("prices.json", import.meta.url), "utf8"));
  const retrievedAt = new Date().toISOString().slice(0, 10);
  const speech = await query("productName eq 'Azure Speech' and priceType eq 'Consumption'");
  // Commercial regions that publish Voice Live meters (US Gov publishes only a few).
  const regions = [...new Set(speech.filter(i => i.meterName.startsWith("Voice Live") && !i.armRegionName.startsWith("usgov"))
    .map(i => i.armRegionName)), ...Object.keys(VOICE_LIVE_FALLBACK)].sort();
  await mkdir(new URL("prices/", import.meta.url), { recursive: true });
  const index = [];
  for (const region of regions) {
    const models = await query(`armRegionName eq '${region}' and serviceName eq 'Foundry Models' and priceType eq 'Consumption'`);
    const snapshot = buildSnapshot(template, region, [...speech, ...models], retrievedAt);
    await writeFile(new URL(`prices/${region}.json`, import.meta.url), format(snapshot));
    index.push({ id: region, name: snapshot.regionName, unpublished: snapshot.unpublished.length });
    console.log(`${region}: ${snapshot.meters.length} meters, ${snapshot.unpublished.length} unpublished`);
  }
  await writeFile(new URL("prices/index.json", import.meta.url), `${JSON.stringify({ retrievedAt, regions: index }, null, 2)}\n`);
}
