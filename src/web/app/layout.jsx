import "./globals.css"

export const metadata = {
  title: "Insole replay | Personal Health",
  description: "Inspect and replay synthetic pressure captures locally.",
}

export default function RootLayout({ children }) {
  return (
    <html lang="en">
      <body>{children}</body>
    </html>
  )
}
