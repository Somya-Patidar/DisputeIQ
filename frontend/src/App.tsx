import type { ReactElement } from 'react'
import { Card, CardDescription, CardHeader } from '@/components/ui/card'
import illustration from '@/assets/card-search.svg'

export default function App(): ReactElement {
  return (
    <main className="grid min-h-dvh place-items-center p-5 sm:p-10">
      <Card className="shell w-full max-w-md items-center gap-6 rounded-3xl px-5 pt-12 pb-5 shadow-xl shadow-blue-950/5 ring-slate-200 md:max-w-4xl md:flex-row md:justify-between md:py-12 md:pr-8 md:pl-14 lg:pl-20">
        <CardHeader className="w-full justify-items-center gap-0 px-0 text-center md:flex-1 md:justify-items-start md:text-left">
          <img src="/disputeiq.svg" alt="" width="52" height="52" className="mb-5" />
          <h1 className="text-5xl font-semibold tracking-[-0.055em] sm:text-6xl lg:text-7xl">
            Dispute<span className="text-primary">IQ</span>
          </h1>
          <CardDescription className="mt-3 text-base text-balance sm:text-lg lg:text-xl">
            Banking Dispute Investigation
          </CardDescription>
        </CardHeader>
        <img src={illustration} alt="" className="w-4/5 max-w-96 md:w-1/2" />
      </Card>
    </main>
  )
}
