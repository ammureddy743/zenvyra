import Link from "next/link";

export const metadata = {
  title: "Privacy Policy — Zenvyra",
  description:
    "Privacy Policy for Zenvyra AI Photo & Video Editing Studio, including Google OAuth data handling, 24-hour file deletion, and user rights.",
};

export default function PrivacyPage() {
  return (
    <div className="mx-auto max-w-3xl px-4 py-12 sm:px-6 lg:px-8 space-y-8">
      <div className="space-y-2 border-b border-zinc-200 dark:border-zinc-800 pb-6">
        <h1 className="text-3xl font-bold tracking-tight">
          Zenvyra Privacy Policy
        </h1>
        <p className="text-sm text-zinc-500 dark:text-zinc-400">
          Last updated: December 2026 · Applies to{" "}
          <Link href="/" className="underline hover:text-violet-600 dark:hover:text-violet-400">
            https://zenvyra-sage.vercel.app
          </Link>
        </p>
        <p className="text-sm leading-relaxed text-zinc-700 dark:text-zinc-300 pt-2">
          Zenvyra (&ldquo;we&rdquo;, &ldquo;our&rdquo;, or &ldquo;us&rdquo;) operates the Zenvyra AI Photo &amp;
          Video Editing Studio web application. This Privacy Policy explains what
          information we collect, how we use and protect it, how Google Sign-In
          account data is handled, and what rights you have over your data.
        </p>
      </div>

      <section className="space-y-2 text-sm leading-relaxed text-zinc-700 dark:text-zinc-300">
        <h2 className="text-lg font-semibold text-zinc-900 dark:text-zinc-100">
          1. Information We Collect &amp; Google Sign-In Data
        </h2>
        <p>
          You can browse Zenvyra and explore our editing workspace without creating
          an account. If you choose to sign in with Email or{" "}
          <strong>Google Sign-In</strong>, Zenvyra uses Supabase Authentication
          and requests only basic Google OAuth identity scopes (
          <code>openid</code>, <code>email</code>, and <code>profile</code>).
          Through Google Sign-In, we receive only:
        </p>
        <ul className="list-disc pl-5 space-y-1">
          <li>Your email address</li>
          <li>Your display name (full name)</li>
          <li>Your unique account identifier and profile avatar URL (if provided)</li>
        </ul>
        <p>
          Zenvyra does <strong>not</strong> access, read, or request your Google
          Drive files, Gmail messages, contacts, calendar, or any sensitive or
          restricted Google Workspace scopes.
        </p>
      </section>

      <section className="space-y-2 text-sm leading-relaxed text-zinc-700 dark:text-zinc-300">
        <h2 className="text-lg font-semibold text-zinc-900 dark:text-zinc-100">
          2. How We Use Information &amp; Limited Use Compliance
        </h2>
        <p>We use your account information strictly to:</p>
        <ul className="list-disc pl-5 space-y-1">
          <li>Authenticate your sign-in session and identify your account</li>
          <li>Display your signed-in profile in the Zenvyra navigation bar</li>
          <li>Manage your daily free AI editing credits and usage limits</li>
          <li>Respond to support, privacy, or account-deletion inquiries</li>
        </ul>
        <p>
          We never sell, rent, or trade your personal information or Google user
          data to advertisers, data brokers, or third parties, and we never use
          Google user data for targeted advertising or AI model training.
          Zenvyra&apos;s use and transfer of information received from Google APIs
          adheres to the{" "}
          <a
            href="https://developers.google.com/terms/api-data-user-data-policy"
            target="_blank"
            rel="noopener noreferrer"
            className="text-violet-600 dark:text-violet-400 underline"
          >
            Google API Services User Data Policy
          </a>
          , including the Limited Use requirements.
        </p>
      </section>

      <section className="space-y-2 text-sm leading-relaxed text-zinc-700 dark:text-zinc-300">
        <h2 className="text-lg font-semibold text-zinc-900 dark:text-zinc-100">
          3. Uploaded Images, Videos &amp; 24-Hour Automatic Deletion
        </h2>
        <p>
          Browser-based edits in our Photo Editor and Video Editor run locally in
          your browser whenever possible. When you use AI server tools
          (Background Remover, Image Upscaler, Object Remover, Old Photo
          Restorer, Passport Photo Maker, or AI Image Generator), your uploaded
          media is transmitted over encrypted HTTPS solely to perform the editing
          operation you requested.
        </p>
        <p>
          Temporary uploaded files and generated outputs on our processing servers
          are automatically deleted within 24 hours, are never shared publicly,
          and are never used to train third-party AI or machine learning models.
        </p>
      </section>

      <section className="space-y-2 text-sm leading-relaxed text-zinc-700 dark:text-zinc-300">
        <h2 className="text-lg font-semibold text-zinc-900 dark:text-zinc-100">
          4. Cookies, Local Storage &amp; Session Management
        </h2>
        <p>
          Zenvyra uses essential browser storage (<code>localStorage</code> and
          authentication session tokens) solely to keep you signed in, remember
          your light/dark theme preference, and track daily free editing credits.
          We do not run third-party advertising trackers or cross-site ad
          cookies.
        </p>
      </section>

      <section className="space-y-2 text-sm leading-relaxed text-zinc-700 dark:text-zinc-300">
        <h2 className="text-lg font-semibold text-zinc-900 dark:text-zinc-100">
          5. Third-Party Infrastructure &amp; Data Security
        </h2>
        <p>
          All traffic to and from Zenvyra is protected in transit using HTTPS/TLS
          encryption. To operate the service, we rely on trusted infrastructure
          providers strictly as data processors:
        </p>
        <ul className="list-disc pl-5 space-y-1">
          <li>
            <strong>Supabase:</strong> User authentication and OAuth session
            management
          </li>
          <li>
            <strong>Vercel:</strong> Web application hosting and CDN delivery
          </li>
          <li>
            <strong>Google Cloud Run:</strong> Ephemeral backend execution for AI
            image processing
          </li>
        </ul>
      </section>

      <section className="space-y-2 text-sm leading-relaxed text-zinc-700 dark:text-zinc-300">
        <h2 className="text-lg font-semibold text-zinc-900 dark:text-zinc-100">
          6. Data Retention, Revoking Access &amp; Your Rights
        </h2>
        <p>
          We retain basic account authentication records only while your account
          remains active. You can sign out at any time from Zenvyra, revoke
          Zenvyra&apos;s Google Sign-In permissions at any time from your{" "}
          <a
            href="https://myaccount.google.com/permissions"
            target="_blank"
            rel="noopener noreferrer"
            className="text-violet-600 dark:text-violet-400 underline"
          >
            Google Account Permissions
          </a>{" "}
          page, or request full deletion of your account data by emailing us.
        </p>
      </section>

      <section className="space-y-2 text-sm leading-relaxed text-zinc-700 dark:text-zinc-300">
        <h2 className="text-lg font-semibold text-zinc-900 dark:text-zinc-100">
          7. Contact Us
        </h2>
        <p>
          If you have any questions about this Privacy Policy, our data
          practices, or would like to request access to or deletion of your
          personal data, please contact us at{" "}
          <a
            href="mailto:gurralaammureddy@gmail.com"
            className="text-violet-600 dark:text-violet-400 underline"
          >
            gurralaammureddy@gmail.com
          </a>
          .
        </p>
      </section>
    </div>
  );
}
