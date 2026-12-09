declare i8 @llvm.coro.suspend(token, i1)

define internal ptr @bad() presplitcoroutine {
keel.sl.entry:
  %keel.sl.b0.i0.slot = alloca i64
  %state = call i8 @llvm.coro.suspend(token none, i1 false)
  switch i8 %state, label %keel.sl.suspend [
    i8 0, label %keel.sl.resume
    i8 1, label %keel.sl.destroy
  ]
keel.sl.resume:
  %bad = load i64, ptr %keel.sl.b0.i0.slot
  ret ptr null
keel.sl.destroy:
  ret ptr null
keel.sl.suspend:
  ret ptr null
}
