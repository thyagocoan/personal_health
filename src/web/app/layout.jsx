import "./globals.css"

export const metadata = {
  title: "Personal Health | Synthetic workspace",
  description: "Explore synthetic health records, activity and research features locally.",
}

export default function RootLayout({ children }) {
  return (
    <html lang="en">
      <body>{children}</body>
    </html>
  )
}
