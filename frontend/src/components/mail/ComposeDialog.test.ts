import { describe, expect, it } from "vitest";
import { templateFor } from "@/components/mail/ComposeDialog";

const R = "You can reply to this email and attach photos or PDFs.";

describe("templateFor", () => {
  it("lists missing documents", () => {
    expect(templateFor("missing", { missing: ["1601-C · Oct 2026", "2550-Q · Q3 2026"] })).toEqual({
      subject: "Missing documents",
      body: `Hi,\n\nWe still need these documents to finish your filings:\n\n• 1601-C · Oct 2026\n• 2550-Q · Q3 2026\n• \n\n${R}\n\nThank you.`,
    });
  });
  it("asks for a re-send, with and without a document", () => {
    expect(templateFor("resend", { missing: [], documentLabel: "Invoice Acme 2026-10-04", page: 2 })).toEqual({
      subject: "Please re-send a document",
      body: `Hi,\n\nPage 2 of Invoice Acme 2026-10-04 is cut off or blurry. Could you send a clearer copy?\n\n${R}\n\nThank you.`,
    });
    expect(templateFor("resend", { missing: [] }).body).toContain("of one of the documents you sent is");
  });
  it("says something looks wrong", () => {
    expect(templateFor("wrong", { missing: [], documentLabel: "Invoice Acme" })).toEqual({
      subject: "Please check a document",
      body: "Hi,\n\nSomething on Invoice Acme doesn't look right: \n\nCould you check it and send a corrected copy if needed?\n\nThank you.",
    });
  });
});
