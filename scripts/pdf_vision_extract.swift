import Foundation
import PDFKit
import Vision
import AppKit

guard CommandLine.arguments.count >= 2 else {
    fputs("Usage: swift pdf_vision_extract.swift <pdf_path> [--ocr] [--force-ocr]\n", stderr)
    exit(2)
}

let pdfPath = CommandLine.arguments[1]
let forceOCR = CommandLine.arguments.contains("--force-ocr")
let enableOCR = forceOCR || CommandLine.arguments.contains("--ocr")
let url = URL(fileURLWithPath: pdfPath)

guard let doc = PDFDocument(url: url) else {
    fputs("Failed to open PDF: \(pdfPath)\n", stderr)
    exit(1)
}

func ocrPage(_ page: PDFPage) -> String {
    let cropBox = page.bounds(for: .cropBox)
    let rot = ((page.rotation % 360) + 360) % 360
    let isRotated90 = (rot == 90 || rot == 270)
    let outW = isRotated90 ? cropBox.height : cropBox.width
    let outH = isRotated90 ? cropBox.width : cropBox.height
    let scale: CGFloat = 2.0
    let width = max(1, Int(ceil(outW * scale)))
    let height = max(1, Int(ceil(outH * scale)))

    guard let colorSpace = CGColorSpace(name: CGColorSpace.sRGB),
          let ctx = CGContext(
              data: nil,
              width: width,
              height: height,
              bitsPerComponent: 8,
              bytesPerRow: 0,
              space: colorSpace,
              bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
          ) else {
        return ""
    }

    ctx.setFillColor(NSColor.white.cgColor)
    ctx.fill(CGRect(x: 0, y: 0, width: width, height: height))
    ctx.scaleBy(x: scale, y: scale)
    page.draw(with: .cropBox, to: ctx)

    guard let cgImage = ctx.makeImage() else {
        return ""
    }

    let request = VNRecognizeTextRequest()
    request.recognitionLevel = .accurate
    request.recognitionLanguages = ["ko-KR", "en-US"]
    request.usesLanguageCorrection = true

    let handler = VNImageRequestHandler(cgImage: cgImage, options: [:])
    do {
        try handler.perform([request])
    } catch {
        fputs("Vision OCR error: \(error)\n", stderr)
        return ""
    }

    guard let observations = request.results else { return "" }
    // Vision boundingBox origin is bottom-left; sort top-to-bottom, then left-to-right.
    let sorted = observations.sorted { a, b in
        let ay = a.boundingBox.midY
        let by = b.boundingBox.midY
        if abs(ay - by) > 0.012 {
            return ay > by
        }
        return a.boundingBox.minX < b.boundingBox.minX
    }

    var lines: [String] = []
    for obs in sorted {
        if let candidate = obs.topCandidates(1).first {
            let txt = candidate.string.trimmingCharacters(in: .whitespacesAndNewlines)
            if !txt.isEmpty {
                lines.append(txt)
            }
        }
    }
    return lines.joined(separator: "\n")
}

for i in 0..<doc.pageCount {
    guard let page = doc.page(at: i) else { continue }
    let nativeText = (page.string ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
    let compactCount = nativeText.replacingOccurrences(of: "\\s+", with: "", options: .regularExpression).count
    if !forceOCR && (compactCount >= 15 || !enableOCR) {
        if !nativeText.isEmpty {
            print(nativeText)
        }
    } else {
        let ocrText = ocrPage(page)
        if !ocrText.isEmpty {
            print(ocrText)
        }
    }
}
