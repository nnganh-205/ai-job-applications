// Compatibility with CVs extracted before prose was consolidated into one field.
export const contentFields = {
  experience: ["description", "responsibilities", "achievements", "original_bullets"],
  project: ["description", "objectives", "responsibilities", "contributions", "outcomes", "original_bullets"],
  education: ["details", "academic_achievements", "relevant_coursework", "original_description"],
  involvement: ["description", "responsibilities", "achievements"],
};

export function consolidateProfileContent(profile) {
  const result = { ...profile };
  for (const [section, fields] of Object.entries(contentFields)) {
    result[section] = (profile[section] || []).map((entry) => {
      const seen = new Set();
      const lines = [];
      for (const field of fields) {
        const values = typeof entry[field] === "string" ? [entry[field]] : entry[field] || [];
        for (const text of values) {
          for (const line of text.split(/\r?\n/)) {
            const key = line.normalize("NFC").trim().replace(/\s+/g, " ");
            if (key && !seen.has(key)) {
              lines.push(line.trim());
              seen.add(key);
            }
          }
        }
      }
      return { ...entry, ...Object.fromEntries(fields.map((field, index) => [
        field, index === 0 ? lines : field === "original_description" ? null : [],
      ])) };
    });
  }
  return result;
}
