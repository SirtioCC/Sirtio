import Link from "next/link";
import { notFound } from "next/navigation";
import Nav from "@/components/Nav";
import LiveTraderView from "@/components/LiveTraderView";
import { liveLookup, fetchProfile, FULL_WALLET_RE, type LiveLookupResult } from "@/lib/liveLookup";

// Live Sirtio Score for a wallet Sirtio does not track (moved here from
// app/trader/[wallet]/page.tsx on 2026-12-09 so that route can be cached).
// Scored from Polymarket's public API at request time; nothing is saved.
// Always dynamic: a failed lookup must not be cached, so "try again in a
// minute" works. Polymarket responses are still cached at the fetch layer
// (lib/liveLookup.ts, 200s only), so this does not add API load.
export const dynamic = "force-dynamic";

type LivePageProps = {
  params: Promise<{ wallet: string }>;
};

function normalize(raw: string): string | null {
  const wallet = decodeURIComponent(raw).trim().toLowerCase();
  return FULL_WALLET_RE.test(wallet) ? wallet : null;
}

export async function generateMetadata({ params }: LivePageProps) {
  const { wallet: raw } = await params;
  const wallet = normalize(raw);
  if (!wallet) return { title: "Trader Not Found" };
  // Live-lookup pages are thin, unsaved, and infinite in number -- keep
  // them out of Google's index so they can't dilute the real trader pages.
  const { username } = await fetchProfile(wallet);
  return {
    title: `${username ?? `${wallet.slice(0, 8)}...`}: Live Sirtio Score`,
    robots: { index: false, follow: true },
  };
}

export default async function LiveTraderPage({ params }: LivePageProps) {
  const { wallet: raw } = await params;
  const wallet = normalize(raw);
  if (!wallet) notFound();

  let live: LiveLookupResult | null = null;
  try {
    live = await liveLookup(wallet);
  } catch (err) {
    console.error("liveLookup failed", wallet, err);
  }

  if (live) {
    return (
      <div className="min-h-screen">
        <Nav />
        <LiveTraderView result={live} />
      </div>
    );
  }
  return (
    <div className="min-h-screen">
      <Nav />
      <section className="max-w-3xl mx-auto px-6 py-20 text-center">
        <p className="font-[family-name:var(--font-display)] text-3xl text-parchment mb-4">
          Polymarket did not respond
        </p>
        <p className="text-body mb-8">
          We could not get this wallet&apos;s positions from Polymarket just now. Try again in a minute.
        </p>
        <Link href="/leaderboard" className="text-accent hover:underline">
          View the leaderboard --&gt;
        </Link>
      </section>
    </div>
  );
}
