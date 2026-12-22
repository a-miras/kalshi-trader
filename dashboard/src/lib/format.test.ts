import { describe, expect, it } from "vitest";

import {
  contractCost,
  formatCount,
  formatMoney,
  formatPrice,
  formatProbability,
  subtractMoney,
  timeAgo,
  toScaled,
  tone,
} from "./format";

describe("toScaled", () => {
  it("is exact and rounds half away from zero", () => {
    expect(toScaled("12.3400", 2)).toBe(1234n);
    expect(toScaled("0.005", 2)).toBe(1n);
    expect(toScaled("0.0049", 2)).toBe(0n);
    expect(toScaled("-0.005", 2)).toBe(-1n);
    expect(toScaled("-0.0001", 2)).toBe(0n);
    expect(toScaled("7", 4)).toBe(70000n);
  });

  it("keeps more digits than a float can hold", () => {
    expect(toScaled("9007199254740993.10", 2)).toBe(900719925474099310n);
  });

  it("rejects non-decimals", () => {
    expect(() => toScaled("1e3", 2)).toThrow();
    expect(() => toScaled("abc", 2)).toThrow();
    expect(() => toScaled("", 2)).toThrow();
  });
});

describe("formatMoney", () => {
  it("formats dollars", () => {
    expect(formatMoney("1234.5000")).toBe("$1,234.50");
    expect(formatMoney("0.0175")).toBe("$0.02");
    expect(formatMoney("-0.5")).toBe("-$0.50");
    expect(formatMoney("0.0000")).toBe("$0.00");
    expect(formatMoney(null)).toBe("–");
  });

  it("can show a plus sign", () => {
    expect(formatMoney("1.25", { signed: true })).toBe("+$1.25");
    expect(formatMoney("-1.25", { signed: true })).toBe("-$1.25");
    expect(formatMoney("0", { signed: true })).toBe("$0.00");
  });
});

describe("prices, probabilities and counts", () => {
  it("shows prices in cents", () => {
    expect(formatPrice("0.4500")).toBe("45¢");
    expect(formatPrice("0.4550")).toBe("45.5¢");
    expect(formatPrice("0.0100")).toBe("1¢");
    expect(formatPrice("1.0000")).toBe("100¢");
    expect(formatPrice(undefined)).toBe("–");
  });

  it("shows probabilities as percentages", () => {
    expect(formatProbability("0.5200")).toBe("52%");
    expect(formatProbability("0.5025")).toBe("50.25%");
  });

  it("shows counts without trailing zeros", () => {
    expect(formatCount("2.00")).toBe("2");
    expect(formatCount("3.50")).toBe("3.5");
    expect(formatCount("-4.00")).toBe("-4");
    expect(formatCount("12000.00")).toBe("12,000");
  });
});

describe("tone and subtractMoney", () => {
  it("classifies sign", () => {
    expect(tone("0.0001")).toBe("pos");
    expect(tone("-2")).toBe("neg");
    expect(tone("0.0000")).toBe("zero");
    expect(tone(null)).toBe("zero");
  });

  it("subtracts exactly", () => {
    expect(subtractMoney("0.3000", "0.1000")).toBe("0.2000");
    expect(subtractMoney("1.2500", "3.0000")).toBe("-1.7500");
    expect(subtractMoney("999.6300", "1000.0000")).toBe("-0.3700");
    expect(subtractMoney("1.2500", "-3.0000")).toBe("4.2500");
  });
});

describe("timeAgo", () => {
  const now = new Date("2026-12-07T15:00:00Z");
  it("is human readable", () => {
    expect(timeAgo(null, now)).toBe("never");
    expect(timeAgo("2026-12-07T14:59:55Z", now)).toBe("just now");
    expect(timeAgo("2026-12-07T14:59:30Z", now)).toBe("30s ago");
    expect(timeAgo("2026-12-07T14:57:00Z", now)).toBe("3m ago");
    expect(timeAgo("2026-12-07T12:00:00Z", now)).toBe("3h ago");
    expect(timeAgo("2026-12-04T15:00:00Z", now)).toBe("3d ago");
  });
});

describe("contractCost", () => {
  it("multiplies price by count exactly", () => {
    expect(contractCost("0.4500", "3.00")).toBe("1.350000");
    expect(contractCost("0.0100", "0.50")).toBe("0.005000");
    expect(formatMoney(contractCost("0.3300", "3.00"))).toBe("$0.99");
  });
});
