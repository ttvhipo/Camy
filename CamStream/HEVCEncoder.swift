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
        let w = Int32(CVPixelBufferGetWidth(pb)), h = Int32(CVPixelBufferGetHeight(pb))
        lock.lock()
        if session == nil || w != width || h != height { create(w, h) }
        let s = session
        let fk = forceKey
        forceKey = false
        lock.unlock()
        guard let s = s else { return }

        let props: CFDictionary? = fk ? [kVTEncodeFrameOptionKey_ForceKeyFrame: true] as CFDictionary : nil
        VTCompressionSessionEncodeFrame(s, imageBuffer: pb, presentationTimeStamp: pts,
                                        duration: .invalid, frameProperties: props,
                                        infoFlagsOut: nil) { [weak self] status, _, sbuf in
            guard status == noErr, let sbuf = sbuf else { return }
            self?.handle(sbuf)
        }
    }

    private func create(_ w: Int32, _ h: Int32) {
        if let old = session { VTCompressionSessionInvalidate(old) }
        var s: VTCompressionSession?
        let spec: [CFString: Any] = [kVTVideoEncoderSpecification_EnableHardwareAcceleratedVideoEncoder: true]
        let st = VTCompressionSessionCreate(allocator: nil, width: w, height: h,
                                            codecType: kCMVideoCodecType_HEVC,
                                            encoderSpecification: spec as CFDictionary,
                                            imageBufferAttributes: nil, compressedDataAllocator: nil,
                                            outputCallback: nil, refcon: nil,
                                            compressionSessionOut: &s)
        guard st == noErr, let s = s else { return }
        func set(_ k: CFString, _ v: CFTypeRef) { VTSessionSetProperty(s, key: k, value: v) }
        set(kVTCompressionPropertyKey_RealTime, kCFBooleanTrue)
        set(kVTCompressionPropertyKey_ProfileLevel, kVTProfileLevel_HEVC_Main_AutoLevel)
        set(kVTCompressionPropertyKey_AverageBitRate, NSNumber(value: bitrate))
        set(kVTCompressionPropertyKey_DataRateLimits,
            [NSNumber(value: bitrate * 2 / 8), NSNumber(value: 1)] as CFArray)
        set(kVTCompressionPropertyKey_ExpectedFrameRate, NSNumber(value: fps))
        set(kVTCompressionPropertyKey_MaxKeyFrameIntervalDuration, NSNumber(value: 2))
        set(kVTCompressionPropertyKey_AllowFrameReordering, kCFBooleanFalse)
        VTCompressionSessionPrepareToEncodeFrames(s)
        session = s; width = w; height = h
    }

    // AVCC (length-prefixed) -> Annex B (start codes), VPS/SPS/PPS before every keyframe
    private func handle(_ sbuf: CMSampleBuffer) {
        guard let block = CMSampleBufferGetDataBuffer(sbuf),
              let fd = CMSampleBufferGetFormatDescription(sbuf) else { return }
        let start: [UInt8] = [0, 0, 0, 1]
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
                var ptr: UnsafePointer<UInt8>?
                var size = 0
                CMVideoFormatDescriptionGetHEVCParameterSetAtIndex(
                    fd, parameterSetIndex: i, parameterSetPointerOut: &ptr, parameterSetSizeOut: &size,
                    parameterSetCountOut: nil, nalUnitHeaderLengthOut: nil)
                if let ptr = ptr { out.append(contentsOf: start); out.append(ptr, count: size) }
            }
        }

        var length = 0
        var base: UnsafeMutablePointer<Int8>?
        CMBlockBufferGetDataPointer(block, atOffset: 0, lengthAtOffsetOut: nil,
                                    totalLengthOut: &length, dataPointerOut: &base)
        guard let base = base else { return }
        var off = 0
        while off + 4 <= length {
            var n: UInt32 = 0
            memcpy(&n, base + off, 4)
            n = CFSwapInt32BigToHost(n)
            out.append(contentsOf: start)
            out.append(Data(bytes: base + off + 4, count: Int(n)))
            off += 4 + Int(n)
        }
        onData?(out, isKey)
    }
}
