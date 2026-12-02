import VideoToolbox

final class HEVCEncoder {
    var bitrate = 40_000_000
    var fps = 30
    var onData: ((Data, Bool) -> Void)?   // (annex-b data, isKeyframe)

    private var session: VTCompressionSession?
    private var width: Int32 = 0
    private var height: Int32 = 0
    private var forceKey = false
    private let lock = NSLock()

    func reset() {
        lock.lock(); defer { lock.unlock() }
        if let s = session { VTCompressionSessionInvalidate(s) }
        session = nil
    }

    func requestKeyFrame() {
        lock.lock(); forceKey = true; lock.unlock()
    }

    func encode(_ pb: CVPixelBuffer, pts: CMTime) {
        let w = Int32(CVPixelBufferGetWidth(pb))
        let h = Int32(CVPixelBufferGetHeight(pb))

        lock.lock()
        if session == nil || w != width || h != height { create(w, h) }
        let current = session
        let wantKey = forceKey
        forceKey = false
        lock.unlock()

        guard let comp = current else { return }

        var props: CFDictionary?
        if wantKey {
            let d: [String: Any] = [kVTEncodeFrameOptionKey_ForceKeyFrame as String: true]
            props = d as CFDictionary
        }

        VTCompressionSessionEncodeFrame(comp,
                                        imageBuffer: pb,
                                        presentationTimeStamp: pts,
                                        duration: CMTime.invalid,
                                        frameProperties: props,
                                        infoFlagsOut: nil) { [weak self] status, _, sbuf in
            guard status == noErr, let sbuf = sbuf else { return }
            self?.handle(sbuf)
        }
    }

    // Must be called with `lock` held.
    private func create(_ w: Int32, _ h: Int32) {
        if let old = session { VTCompressionSessionInvalidate(old) }
        session = nil

        let specDict: [String: Any] = [
            kVTVideoEncoderSpecification_EnableHardwareAcceleratedVideoEncoder as String: true
        ]
        var created: VTCompressionSession?
        let status = VTCompressionSessionCreate(allocator: nil,
                                                width: w,
                                                height: h,
                                                codecType: kCMVideoCodecType_HEVC,
                                                encoderSpecification: specDict as CFDictionary,
                                                imageBufferAttributes: nil,
                                                compressedDataAllocator: nil,
                                                outputCallback: nil,
                                                refcon: nil,
                                                compressionSessionOut: &created)
        guard status == noErr, let comp = created else { return }

        func setProp(_ key: CFString, _ value: CFTypeRef) {
            VTSessionSetProperty(comp, key: key, value: value)
        }
        setProp(kVTCompressionPropertyKey_RealTime, kCFBooleanTrue)
        setProp(kVTCompressionPropertyKey_ProfileLevel, kVTProfileLevel_HEVC_Main_AutoLevel)
        setProp(kVTCompressionPropertyKey_AverageBitRate, NSNumber(value: bitrate))
        let limits: [NSNumber] = [NSNumber(value: bitrate * 2 / 8), NSNumber(value: 1)]
        setProp(kVTCompressionPropertyKey_DataRateLimits, limits as CFArray)
        setProp(kVTCompressionPropertyKey_ExpectedFrameRate, NSNumber(value: fps))
        setProp(kVTCompressionPropertyKey_MaxKeyFrameIntervalDuration, NSNumber(value: 2))
        setProp(kVTCompressionPropertyKey_AllowFrameReordering, kCFBooleanFalse)
        VTCompressionSessionPrepareToEncodeFrames(comp)

        session = comp
        width = w
        height = h
    }

    // AVCC (length-prefixed) -> Annex B (start codes), VPS/SPS/PPS before every keyframe
    private func handle(_ sbuf: CMSampleBuffer) {
        guard let block = CMSampleBufferGetDataBuffer(sbuf),
              let fd = CMSampleBufferGetFormatDescription(sbuf) else { return }
        let startCode: [UInt8] = [0, 0, 0, 1]
        var out = Data()

        let atts = CMSampleBufferGetSampleAttachmentsArray(sbuf, createIfNecessary: false) as? [[CFString: Any]]
        let notSync = (atts?.first?[kCMSampleAttachmentKey_NotSync] as? Bool) ?? false
        let isKey = !notSync

        if isKey {
            var count = 0
            CMVideoFormatDescriptionGetHEVCParameterSetAtIndex(
                fd, parameterSetIndex: 0, parameterSetPointerOut: nil, parameterSetSizeOut: nil,
                parameterSetCountOut: &count, nalUnitHeaderLengthOut: nil)
            for i in 0..<count {
                var paramPtr: UnsafePointer<UInt8>?
                var paramSize = 0
                CMVideoFormatDescriptionGetHEVCParameterSetAtIndex(
                    fd, parameterSetIndex: i, parameterSetPointerOut: &paramPtr, parameterSetSizeOut: &paramSize,
                    parameterSetCountOut: nil, nalUnitHeaderLengthOut: nil)
                if let p = paramPtr {
                    out.append(contentsOf: startCode)
                    out.append(p, count: paramSize)
                }
            }
        }

        var length = 0
        var rawBase: UnsafeMutablePointer<Int8>?
        CMBlockBufferGetDataPointer(block, atOffset: 0, lengthAtOffsetOut: nil,
                                    totalLengthOut: &length, dataPointerOut: &rawBase)
        guard let base = rawBase else { return }

        var off = 0
        while off + 4 <= length {
            var nalLen: UInt32 = 0
            memcpy(&nalLen, base + off, 4)
            nalLen = CFSwapInt32BigToHost(nalLen)
            out.append(contentsOf: startCode)
            out.append(Data(bytes: base + off + 4, count: Int(nalLen)))
            off += 4 + Int(nalLen)
        }
        onData?(out, isKey)
    }
}
